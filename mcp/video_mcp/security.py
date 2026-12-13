"""Security primitives: local sandboxing, SSRF egress guard/proxy, and host path redaction."""

from __future__ import annotations

import http.client
import io
import ipaddress
import os
import re
import select
import socket
import ssl
import threading
from pathlib import Path
from typing import Any, Callable
from urllib.parse import urljoin, urlsplit

from . import __version__

_URL_SCHEME_RE = re.compile(r"^(?P<scheme>[a-zA-Z][a-zA-Z0-9+.-]*)://")
_LOOPBACK_HOSTS = {"127.0.0.1", "localhost", "::1", "[::1]"}
_BLOCKED_HOSTNAMES = {
    "localhost",
    "localhost.localdomain",
    "ip6-localhost",
    "ip6-loopback",
    "metadata",
    "metadata.google.internal",
    "metadata.goog",
    "instance-data",
}
_BLOCKED_HOST_SUFFIXES = (".localhost", ".local", ".internal", ".home.arpa")
_CGNAT_NET = ipaddress.ip_network("100.64.0.0/10")

# Quoted absolute paths (may contain arbitrary spaces inside quotes)
_QUOTED_WIN_PATH_RE = re.compile(r"""(?P<q>['"])(?:[A-Za-z]:[\\/]|\\\\[A-Za-z0-9._-]+\\)[^'"\r\n]+(?P=q)""")
_QUOTED_POSIX_PATH_RE = re.compile(
    r"""(?P<q>['"])/(?:(?:home|Users|root|tmp|var|etc|opt|usr|mnt|srv|work|private|Volumes|proc|sys|dev|data|app)/[^'"\r\n]+|[A-Za-z0-9._-]+(?:/[^'"\r\n/]+){2,})(?P=q)"""
)

# Unquoted paths supporting arbitrary spaces and paired brackets like "(x86)" or "[1080p]"
# without swallowing surrounding outer parentheses or trailing prose.
_BRACKET_GROUP = r"(?:\([^\r\n\\/:*?\"<>|()]{1,48}\)|\[[^\r\n\\/:*?\"<>|\[\]]{1,48}\])"
_SEG_CHUNK = r"[^\r\n\\/:*?\"<>|;,()\[\]`']+"
_SEG_CHUNK_OPT = r"[^\r\n\\/:*?\"<>|;,()\[\]`']*"
_DIR_SEG = rf"(?:{_SEG_CHUNK}(?:{_BRACKET_GROUP}{_SEG_CHUNK_OPT})*|{_BRACKET_GROUP}{_SEG_CHUNK_OPT})"
_EXT_TAIL = rf"(?:{_SEG_CHUNK}(?:{_BRACKET_GROUP}{_SEG_CHUNK_OPT})*|{_BRACKET_GROUP}{_SEG_CHUNK_OPT})\.[A-Za-z0-9]{{1,8}}(?=[\s\"'`.,;:!?)\]}}]|$)"
_SEG_ATOM_CORE = r"[^\s\\/:*?\"<>|\r\n,;()\[\]`']+"
_SEG_ATOM_CORE_OPT = r"[^\s\\/:*?\"<>|\r\n,;()\[\]`']*"
_SEG_ATOM = rf"(?:{_SEG_ATOM_CORE}(?:{_BRACKET_GROUP}{_SEG_ATOM_CORE_OPT})*|{_BRACKET_GROUP}{_SEG_ATOM_CORE_OPT})"
_STOP_WORDS = r"(?!or |and |to |at |in |on |of |from |for |with |returned |failed |not |is |was |does |exited |cannot |/|\\\\|[A-Za-z]:)"
_NOEXT_TAIL = rf"{_SEG_ATOM}(?: {_STOP_WORDS}{_SEG_ATOM}){{0,4}}"
_PATH_TAIL = rf"(?:{_EXT_TAIL}|{_NOEXT_TAIL})"

_WIN_UNC_PATH_RE = re.compile(rf"\\\\[A-Za-z0-9._-]+\\(?:{_DIR_SEG}\\)*{_PATH_TAIL}")
_WIN_DRIVE_BS_RE = re.compile(rf"(?<![A-Za-z0-9_])[A-Za-z]:\\(?:{_DIR_SEG}\\)*{_PATH_TAIL}")
_WIN_DRIVE_FS_RE = re.compile(rf"(?<![A-Za-z0-9_])[A-Za-z]:/(?:{_DIR_SEG}/)*{_PATH_TAIL}")
_POSIX_ABS_PATH_RE = re.compile(
    rf"(?<![A-Za-z0-9_:/.-])/"
    rf"(?:"
    rf"(?:home|Users|root|tmp|var|etc|opt|usr|mnt|srv|work|private|Volumes|proc|sys|dev|data|app)/(?:{_DIR_SEG}/)*{_PATH_TAIL}"
    rf"|{_SEG_ATOM}/(?:{_DIR_SEG}/)+{_PATH_TAIL}"
    rf")"
)

DnsResolver = Callable[[str, int], list[Any]]


def is_loopback_host(host: str) -> bool:
    return host.strip().lower() in _LOOPBACK_HOSTS


def expand_allowed_hosts(allowed_hosts: list[str] | None) -> list[str]:
    """Ensure loopback entries plus bare and port-wildcard variants for reverse-proxy domains."""
    expanded: list[str] = ["127.0.0.1", "127.0.0.1:*", "localhost", "localhost:*", "[::1]", "[::1]:*"]
    for raw in allowed_hosts or []:
        for item in raw.split(","):
            entry = item.strip().lower()
            if not entry:
                continue
            if entry not in expanded:
                expanded.append(entry)
            if ":" not in entry and not entry.startswith("["):
                with_port = f"{entry}:*"
                if with_port not in expanded:
                    expanded.append(with_port)
    return expanded


def host_matches_allowlist(host_header: str, allowed_hosts: list[str]) -> bool:
    """Match an HTTP Host header against exact entries or `hostname:*` port wildcards."""
    candidate = host_header.strip().lower()
    if not candidate:
        return False

    for pattern in allowed_hosts:
        pat = pattern.strip().lower()
        if not pat:
            continue
        if pat == candidate:
            return True
        if pat.endswith(":*"):
            prefix = pat[:-2]
            if candidate == prefix:
                return True
            if candidate.startswith(prefix + ":"):
                port_part = candidate[len(prefix) + 1 :]
                if port_part.isdigit():
                    return True
    return False


class OutboundTargetDenied(PermissionError):
    """DNS or URL validation identified a forbidden destination."""


def _is_disallowed_ip(ip_obj: ipaddress.IPv4Address | ipaddress.IPv6Address) -> bool:
    if isinstance(ip_obj, ipaddress.IPv6Address) and ip_obj.ipv4_mapped is not None:
        return _is_disallowed_ip(ip_obj.ipv4_mapped)
    if (
        ip_obj.is_private
        or ip_obj.is_loopback
        or ip_obj.is_link_local
        or ip_obj.is_multicast
        or ip_obj.is_reserved
        or ip_obj.is_unspecified
    ):
        return True
    if isinstance(ip_obj, ipaddress.IPv4Address) and ip_obj in _CGNAT_NET:
        return True
    return False


def _default_dns_resolver(hostname: str, port: int) -> list[Any]:
    return socket.getaddrinfo(hostname, port, type=socket.SOCK_STREAM)


def resolve_and_validate_outbound_host(
    hostname: str,
    port: int,
    *,
    resolve_dns: bool = True,
    require_dns: bool = False,
    dns_resolver: DnsResolver | None = None,
) -> list[str]:
    """Validate an outbound hostname/port and return validated IP strings (empty if DNS skipped/unresolved)."""
    host = (hostname or "").strip().lower().strip("[]").rstrip(".")
    if not host:
        raise PermissionError("Outbound target must include a valid hostname.")
    if not (1 <= int(port) <= 65535):
        raise PermissionError(f"Invalid outbound port: {port}")

    if host in _BLOCKED_HOSTNAMES or any(host.endswith(sfx) for sfx in _BLOCKED_HOST_SUFFIXES):
        raise OutboundTargetDenied(f"Outbound URL target {host!r} is blocked (local/internal hostname).")

    ip_literal: ipaddress.IPv4Address | ipaddress.IPv6Address | None = None
    try:
        ip_literal = ipaddress.ip_address(host)
    except ValueError:
        ip_literal = None

    if ip_literal is not None:
        if _is_disallowed_ip(ip_literal):
            raise OutboundTargetDenied(
                f"Outbound URL target IP {ip_literal} is blocked (private, loopback, link-local, or reserved)."
            )
        return [str(ip_literal)]

    validated_v4: list[str] = []
    validated_v6: list[str] = []
    if resolve_dns:
        resolver = dns_resolver or _default_dns_resolver
        try:
            infos = resolver(host, int(port))
        except socket.gaierror as exc:
            if require_dns:
                raise PermissionError(f"Failed to resolve outbound host {host!r}: {exc}") from exc
            return []
        for info in infos:
            sockaddr = info[4]
            if not sockaddr:
                continue
            raw_ip = str(sockaddr[0]).split("%", 1)[0]
            try:
                resolved_ip = ipaddress.ip_address(raw_ip)
            except ValueError:
                continue
            if _is_disallowed_ip(resolved_ip):
                raise OutboundTargetDenied(
                    f"Outbound URL host {host!r} resolved to a blocked private/internal IP ({resolved_ip})."
                )
            if isinstance(resolved_ip, ipaddress.IPv4Address):
                if raw_ip not in validated_v4:
                    validated_v4.append(raw_ip)
            else:
                if raw_ip not in validated_v6:
                    validated_v6.append(raw_ip)
        validated_ips = validated_v4 + validated_v6
        if require_dns and not validated_ips:
            raise PermissionError(f"Outbound host {host!r} did not resolve to any permitted public IP.")
        return validated_ips
    return []


def validate_outbound_url(
    url: str,
    *,
    resolve_dns: bool = True,
    require_dns: bool = False,
    dns_resolver: DnsResolver | None = None,
) -> str:
    """Enforce SSRF outbound boundary on video URLs (blocks loopback/private/link-local/metadata IPs & hosts)."""
    clean = (url or "").strip()
    parts = urlsplit(clean)
    scheme = parts.scheme.lower()
    if scheme not in {"http", "https"}:
        raise PermissionError(
            f"Unsupported URL scheme {scheme!r} in source. Only http:// and https:// URLs are permitted."
        )
    if parts.username or parts.password:
        raise PermissionError("Outbound video URLs must not contain embedded user credentials.")

    hostname = (parts.hostname or "").strip().lower().rstrip(".")
    if not hostname:
        raise PermissionError("Outbound video URL must include a valid hostname.")

    try:
        port = parts.port or (443 if scheme == "https" else 80)
    except ValueError as exc:
        raise PermissionError(f"Invalid port in outbound URL: {exc}") from exc

    resolve_and_validate_outbound_host(
        hostname,
        port,
        resolve_dns=resolve_dns,
        require_dns=require_dns,
        dns_resolver=dns_resolver,
    )
    return clean


def _host_matches_no_proxy(hostname: str) -> bool:
    raw = (os.environ.get("NO_PROXY") or os.environ.get("no_proxy") or "").strip()
    if not raw or not hostname:
        return False
    target = hostname.strip().lower().rstrip(".")
    for item in raw.split(","):
        rule = item.strip().lower().rstrip(".")
        if not rule:
            continue
        if rule == "*":
            return True
        # Strip optional :port from NO_PROXY entry
        if ":" in rule and not rule.startswith("["):
            rule = rule.rsplit(":", 1)[0]
        if rule.startswith("."):
            if target == rule[1:] or target.endswith(rule):
                return True
        elif target == rule or target.endswith("." + rule):
            return True
    return False


def _get_upstream_proxy_url(scheme: str = "https", *, host: str = "") -> str:
    if host and _host_matches_no_proxy(host):
        return ""
    explicit = (os.environ.get("VIDEO_MCP_UPSTREAM_PROXY") or "").strip()
    if explicit.lower() in {"none", "direct", "off"}:
        return ""
    keys = (
        ("VIDEO_MCP_UPSTREAM_PROXY", "HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy")
        if scheme == "https"
        else ("VIDEO_MCP_UPSTREAM_PROXY", "HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy")
    )
    for k in keys:
        val = (os.environ.get(k) or "").strip()
        if val:
            if "://" not in val:
                val = f"http://{val}"
            return val
    return ""


def _format_ip_authority(ip_str: str, port: int) -> str:
    """Format a validated IP literal and port for HTTP CONNECT (brackets IPv6 literals)."""
    if ":" in ip_str and not ip_str.startswith("["):
        return f"[{ip_str}]:{port}"
    return f"{ip_str}:{port}"


class _PrefixedSocket:
    """Thin socket wrapper that replays any bytes already read past HTTP CONNECT headers."""

    def __init__(self, inner: Any, prefix: bytes) -> None:
        self._inner = inner
        self._prefix = bytearray(prefix)

    @property
    def is_tls(self) -> bool:
        return isinstance(self._inner, ssl.SSLSocket) or bool(getattr(self._inner, "is_tls", False))

    def pending(self) -> int:
        base = len(self._prefix)
        inner_pending = getattr(self._inner, "pending", None)
        return base + (int(inner_pending()) if callable(inner_pending) else 0)

    def recv(self, bufsize: int) -> bytes:
        if self._prefix:
            chunk = bytes(self._prefix[:bufsize])
            del self._prefix[:bufsize]
            return chunk
        return self._inner.recv(bufsize)

    def sendall(self, data: bytes) -> None:
        self._inner.sendall(data)

    def send(self, data: bytes) -> int:
        return self._inner.send(data)

    def fileno(self) -> int:
        return self._inner.fileno()

    def settimeout(self, timeout: float | None) -> None:
        self._inner.settimeout(timeout)

    def gettimeout(self) -> float | None:
        return self._inner.gettimeout()

    def makefile(self, mode: str = "r", buffering: int | None = None, **kwargs: Any) -> Any:
        raw = _SocketLikeRawIO(self)
        if "b" in mode:
            if buffering == 0:
                return raw
            buf_sz = buffering if (buffering is not None and buffering > 0) else io.DEFAULT_BUFFER_SIZE
            return io.BufferedReader(raw, buffer_size=buf_sz)
        return io.TextIOWrapper(io.BufferedReader(raw), **kwargs)

    def close(self) -> None:
        self._inner.close()


class _SocketLikeRawIO(io.RawIOBase):
    """Readable RawIOBase adapter for custom socket-like objects used by http.client.HTTPResponse."""

    def __init__(self, sock_obj: Any) -> None:
        self._sock = sock_obj

    def readable(self) -> bool:
        return True

    def readinto(self, b: Any) -> int:
        data = self._sock.recv(len(b))
        n = len(data)
        b[:n] = data
        return n


class _TLSOverTLSSocket:
    """Stdlib TLS-in-TLS socket using SSLContext.wrap_bio + MemoryBIO over an outer SSLSocket.

    Python's SSLContext.wrap_socket() cannot wrap an existing ssl.SSLSocket directly because it
    operates on the raw OS fileno and bypasses the outer TLS layer. Wrapping via MemoryBIO keeps
    both the outer proxy TLS session and inner target TLS handshake + certificate verification intact.
    """

    is_tls = True

    def __init__(
        self,
        outer_sock: Any,
        inner_context: ssl.SSLContext,
        *,
        server_hostname: str,
        initial_bytes: bytes = b"",
    ) -> None:
        self._outer = outer_sock
        self._in_bio = ssl.MemoryBIO()
        self._out_bio = ssl.MemoryBIO()
        if initial_bytes:
            self._in_bio.write(initial_bytes)
        self._sslobj = inner_context.wrap_bio(
            self._in_bio,
            self._out_bio,
            server_hostname=server_hostname,
        )
        self._closed = False

    def _flush_out(self) -> None:
        while self._out_bio.pending > 0:
            chunk = self._out_bio.read(16384)
            if chunk:
                self._outer.sendall(chunk)

    def do_handshake(self) -> None:
        while True:
            try:
                self._sslobj.do_handshake()
                self._flush_out()
                return
            except ssl.SSLWantReadError:
                self._flush_out()
                data = self._outer.recv(16384)
                if not data:
                    raise ssl.SSLEOFError("EOF occurred in violation of protocol during TLS-in-TLS handshake")
                self._in_bio.write(data)
            except ssl.SSLWantWriteError:
                self._flush_out()

    def sendall(self, data: bytes | bytearray | memoryview) -> None:
        view = memoryview(data).cast("B")
        offset = 0
        total = len(view)
        while offset < total:
            try:
                written = self._sslobj.write(view[offset:])
                offset += written
                self._flush_out()
            except ssl.SSLWantWriteError:
                self._flush_out()
            except ssl.SSLWantReadError:
                self._flush_out()
                chunk = self._outer.recv(16384)
                if not chunk:
                    raise ssl.SSLEOFError("EOF occurred while writing to TLS-in-TLS tunnel")
                self._in_bio.write(chunk)

    def send(self, data: bytes | bytearray | memoryview) -> int:
        view = memoryview(data).cast("B")
        if len(view) == 0:
            return 0
        self.sendall(view)
        return len(view)

    def recv(self, bufsize: int = 16384) -> bytes:
        if bufsize <= 0:
            return b""
        while True:
            try:
                return self._sslobj.read(bufsize)
            except ssl.SSLWantReadError:
                self._flush_out()
                chunk = self._outer.recv(16384)
                if not chunk:
                    self._in_bio.write_eof()
                    try:
                        return self._sslobj.read(bufsize)
                    except (ssl.SSLZeroReturnError, ssl.SSLEOFError):
                        return b""
                self._in_bio.write(chunk)
            except ssl.SSLWantWriteError:
                self._flush_out()
            except ssl.SSLZeroReturnError:
                return b""

    def recv_into(self, buffer: Any, nbytes: int = 0) -> int:
        size = nbytes if nbytes > 0 else len(buffer)
        data = self.recv(size)
        n = len(data)
        buffer[:n] = data
        return n

    def pending(self) -> int:
        return self._sslobj.pending()

    def makefile(self, mode: str = "r", buffering: int | None = None, **kwargs: Any) -> Any:
        raw = _SocketLikeRawIO(self)
        if "b" in mode:
            if buffering == 0:
                return raw
            buf_sz = buffering if (buffering is not None and buffering > 0) else io.DEFAULT_BUFFER_SIZE
            return io.BufferedReader(raw, buffer_size=buf_sz)
        return io.TextIOWrapper(io.BufferedReader(raw), **kwargs)

    def settimeout(self, timeout: float | None) -> None:
        self._outer.settimeout(timeout)

    def gettimeout(self) -> float | None:
        return self._outer.gettimeout()

    def getpeercert(self, binary_form: bool = False) -> Any:
        return self._sslobj.getpeercert(binary_form=binary_form)

    def cipher(self) -> Any:
        return self._sslobj.cipher()

    def version(self) -> str | None:
        return self._sslobj.version()

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self._sslobj.unwrap()
            self._flush_out()
        except Exception:
            pass
        try:
            self._outer.close()
        except Exception:
            pass


def _open_upstream_proxy_tunnel(
    upstream_proxy: str,
    target_ip: str,
    target_port: int,
    *,
    timeout: float,
    self_port: int = 0,
    proxy_ssl_context: ssl.SSLContext | None = None,
) -> Any:
    """Open an HTTP CONNECT tunnel via an upstream proxy to a PRE-VALIDATED public IP literal.

    Never sends unvalidated hostnames to the upstream proxy for DNS resolution.
    """
    import base64 as _b64

    up = urlsplit(upstream_proxy)
    up_scheme = up.scheme.lower()
    if up_scheme not in {"http", "https"}:
        raise PermissionError(f"Unsupported upstream proxy scheme {up_scheme!r}; only http/https are allowed.")
    up_host = (up.hostname or "").strip()
    if not up_host:
        raise PermissionError("Upstream proxy URL must include a valid hostname.")
    up_port = up.port or (443 if up_scheme == "https" else 80)
    if self_port and up_host in {"127.0.0.1", "localhost", "::1"} and up_port == self_port:
        raise PermissionError("Upstream proxy points to self.")

    raw_sock = socket.create_connection((up_host, up_port), timeout=timeout)
    try:
        if up_scheme == "https":
            ctx = proxy_ssl_context or ssl.create_default_context()
            up_sock: Any = ctx.wrap_socket(raw_sock, server_hostname=up_host)
        else:
            up_sock = raw_sock
    except Exception:
        raw_sock.close()
        raise

    authority = _format_ip_authority(target_ip, target_port)
    hdrs = [f"CONNECT {authority} HTTP/1.1", f"Host: {authority}"]
    if up.username is not None:
        creds = f"{up.username}:{up.password or ''}".encode("utf-8")
        hdrs.append(f"Proxy-Authorization: Basic {_b64.b64encode(creds).decode('ascii')}")
    hdrs.append("")
    hdrs.append("")
    try:
        up_sock.sendall("\r\n".join(hdrs).encode("ascii"))
        buf = bytearray()
        while b"\r\n\r\n" not in buf and len(buf) < 16384:
            chunk = up_sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
        sep = buf.find(b"\r\n\r\n")
        head_bytes = bytes(buf[:sep]) if sep != -1 else bytes(buf)
        leftover = bytes(buf[sep + 4 :]) if sep != -1 else b""
        status_line = head_bytes.split(b"\r\n", 1)[0].decode("latin-1", errors="ignore").strip()
        status_parts = status_line.split()
        if len(status_parts) < 2 or status_parts[1] != "200":
            raise OSError(f"Upstream proxy CONNECT {authority} failed: {status_line}")
        if leftover:
            return _PrefixedSocket(up_sock, leftover)
        return up_sock
    except Exception:
        up_sock.close()
        raise


class _PinnedIPHTTPSConnection(http.client.HTTPSConnection):
    """HTTPSConnection that connects to a pre-validated IP (direct or via HTTP/HTTPS CONNECT tunnel) with SNI."""

    def __init__(
        self,
        target_ip: str,
        sni_hostname: str,
        port: int,
        timeout: float,
        *,
        upstream_proxy: str = "",
        ssl_context: ssl.SSLContext | None = None,
        proxy_ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        ctx = ssl_context or ssl.create_default_context()
        super().__init__(target_ip, port=port, timeout=timeout, context=ctx)
        self._target_ip = target_ip
        self._sni_hostname = sni_hostname
        self._upstream_proxy = upstream_proxy
        self._proxy_ssl_context = proxy_ssl_context

    def connect(self) -> None:
        if self._upstream_proxy:
            raw_sock = _open_upstream_proxy_tunnel(
                self._upstream_proxy,
                self._target_ip,
                self.port,
                timeout=self.timeout or 15.0,
                proxy_ssl_context=self._proxy_ssl_context,
            )
        else:
            raw_sock = socket.create_connection((self._target_ip, self.port), self.timeout, self.source_address)

        is_already_tls = isinstance(raw_sock, ssl.SSLSocket) or bool(getattr(raw_sock, "is_tls", False))
        if is_already_tls:
            tls_sock = _TLSOverTLSSocket(raw_sock, self._context, server_hostname=self._sni_hostname)
            try:
                tls_sock.do_handshake()
            except Exception:
                tls_sock.close()
                raise
            self.sock = tls_sock  # type: ignore[assignment]
        elif isinstance(raw_sock, _PrefixedSocket):
            tls_sock = _TLSOverTLSSocket(raw_sock, self._context, server_hostname=self._sni_hostname)
            try:
                tls_sock.do_handshake()
            except Exception:
                tls_sock.close()
                raise
            self.sock = tls_sock  # type: ignore[assignment]
        else:
            try:
                self.sock = self._context.wrap_socket(raw_sock, server_hostname=self._sni_hostname)
            except Exception:
                raw_sock.close()
                raise


class _PinnedIPHTTPConnection(http.client.HTTPConnection):
    """HTTPConnection that connects to a pre-validated IP (direct or via upstream CONNECT tunnel)."""

    def __init__(
        self,
        target_ip: str,
        port: int,
        timeout: float,
        *,
        upstream_proxy: str = "",
        proxy_ssl_context: ssl.SSLContext | None = None,
    ) -> None:
        super().__init__(target_ip, port=port, timeout=timeout)
        self._target_ip = target_ip
        self._upstream_proxy = upstream_proxy
        self._proxy_ssl_context = proxy_ssl_context

    def connect(self) -> None:
        if self._upstream_proxy:
            self.sock = _open_upstream_proxy_tunnel(
                self._upstream_proxy,
                self._target_ip,
                self.port,
                timeout=self.timeout or 15.0,
                proxy_ssl_context=self._proxy_ssl_context,
            )
        else:
            self.sock = socket.create_connection((self._target_ip, self.port), self.timeout, self.source_address)


def validate_outbound_redirects(
    url: str,
    *,
    max_redirects: int = 5,
    timeout: float = 5.0,
    dns_resolver: DnsResolver | None = None,
    probe_fn: Callable[[str, float], tuple[int, str | None]] | None = None,
) -> str:
    """Validate an outbound URL and every HTTP redirect hop against the SSRF boundary (fail-closed by default)."""
    current = validate_outbound_url(
        url,
        resolve_dns=True,
        require_dns=False,
        dns_resolver=dns_resolver,
    )

    def _probe_single_method(target: str, method: str, req_timeout: float) -> tuple[int, str | None]:
        parts = urlsplit(target)
        scheme = parts.scheme.lower()
        host = (parts.hostname or "").strip().lower()
        port = parts.port or (443 if scheme == "https" else 80)
        path = parts.path or "/"
        if parts.query:
            path = f"{path}?{parts.query}"
        host_header = parts.netloc

        req_headers = {"Host": host_header, "User-Agent": f"vidinspect-mcp/{__version__}", "Connection": "close"}
        if method == "GET":
            req_headers["Range"] = "bytes=0-0"

        # Always resolve and validate target IPs locally (fail-closed on DNS failure) BEFORE touching
        # any direct socket or upstream proxy; upstream proxy only receives CONNECT <validated_ip>:<port>.
        ips = resolve_and_validate_outbound_host(
            host,
            port,
            resolve_dns=True,
            require_dns=True,
            dns_resolver=dns_resolver,
        )
        upstream = _get_upstream_proxy_url(scheme, host=host)
        last_err: Exception | None = None
        for pinned_ip in ips:
            if scheme == "https":
                conn: http.client.HTTPConnection = _PinnedIPHTTPSConnection(
                    pinned_ip, host, port, req_timeout, upstream_proxy=upstream
                )
            else:
                conn = _PinnedIPHTTPConnection(pinned_ip, port, req_timeout, upstream_proxy=upstream)
            try:
                conn.request(method, path, headers=req_headers)
                resp = conn.getresponse()
                loc = resp.getheader("Location")
                return resp.status, loc
            except (PermissionError, ssl.SSLCertVerificationError):
                raise
            except (OSError, ssl.SSLError, http.client.HTTPException) as exc:
                last_err = exc
            finally:
                conn.close()
        raise last_err or OSError(f"Could not connect to any validated IP for {host}:{port}")

    def _default_probe(target: str, req_timeout: float) -> tuple[int, str | None]:
        try:
            status, loc = _probe_single_method(target, "HEAD", req_timeout)
        except (PermissionError, ssl.SSLCertVerificationError):
            raise
        except Exception:
            return _probe_single_method(target, "GET", req_timeout)
        if status in {403, 405, 501} and not loc:
            return _probe_single_method(target, "GET", req_timeout)
        return status, loc

    prober = probe_fn or _default_probe
    seen: set[str] = {current}
    for _ in range(max(0, int(max_redirects))):
        try:
            status, location = prober(current, timeout)
        except PermissionError:
            raise
        except Exception as exc:
            raise PermissionError(
                f"Outbound URL redirect validation failed closed for {current!r}: {exc}"
            ) from exc
        if status in {301, 302, 303, 307, 308} and location:
            next_url = urljoin(current, location.strip())
            current = validate_outbound_url(
                next_url,
                resolve_dns=True,
                require_dns=False,
                dns_resolver=dns_resolver,
            )
            if current in seen:
                raise PermissionError("Outbound URL redirect loop detected.")
            seen.add(current)
            continue
        return current

    raise PermissionError(f"Outbound URL exceeded maximum redirect limit ({max_redirects}).")


class OutboundSSRFProxy:
    """Local loopback HTTP/HTTPS egress proxy enforcing hop-by-hop SSRF boundaries during real downloads."""

    def __init__(
        self,
        *,
        timeout: float = 15.0,
        dns_resolver: DnsResolver | None = None,
        upstream_proxy: str | None = None,
    ) -> None:
        self.timeout = timeout
        self.dns_resolver = dns_resolver
        self._upstream_proxy_override = None if upstream_proxy is None else upstream_proxy.strip()
        self._server_sock: socket.socket | None = None
        self._thread: threading.Thread | None = None
        self._stop_event = threading.Event()
        self._lock = threading.Lock()
        self.blocked_targets: list[str] = []
        self.port: int = 0

    @property
    def proxy_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _record_block(self, reason: str) -> None:
        with self._lock:
            self.blocked_targets.append(reason)

    def start(self) -> str:
        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(32)
        sock.settimeout(0.5)
        self._server_sock = sock
        self.port = int(sock.getsockname()[1])
        self._stop_event.clear()
        self._thread = threading.Thread(target=self._serve_loop, name="ssrf-egress-proxy", daemon=True)
        self._thread.start()
        return self.proxy_url

    def stop(self) -> None:
        self._stop_event.set()
        if self._server_sock is not None:
            try:
                self._server_sock.close()
            except Exception:
                pass
            self._server_sock = None
        if self._thread is not None and self._thread.is_alive():
            self._thread.join(timeout=2.0)
        self._thread = None

    def __enter__(self) -> "OutboundSSRFProxy":
        self.start()
        return self

    def __exit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        self.stop()

    def _serve_loop(self) -> None:
        sock = self._server_sock
        if sock is None:
            return
        while not self._stop_event.is_set():
            try:
                client, _ = sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            t = threading.Thread(target=self._handle_client, args=(client,), daemon=True)
            t.start()

    def _send_error(self, client: socket.socket, status: int, reason: str, message: str) -> None:
        body = message.encode("utf-8", errors="replace")
        resp = (
            f"HTTP/1.1 {status} {reason}\r\n"
            f"Content-Type: text/plain; charset=utf-8\r\n"
            f"Content-Length: {len(body)}\r\n"
            f"Connection: close\r\n\r\n"
        ).encode("ascii") + body
        try:
            client.sendall(resp)
        except OSError:
            pass

    def _effective_upstream_proxy(self, host: str, scheme: str) -> str:
        if self._upstream_proxy_override is not None:
            return self._upstream_proxy_override
        return _get_upstream_proxy_url(scheme, host=host)

    def _connect_validated(self, host: str, port: int, *, scheme: str = "https") -> Any:
        # Always require local DNS resolution & public IP validation (fail-closed) even when
        # an upstream proxy is configured, and connect ONLY to validated IP literals via CONNECT.
        ips = resolve_and_validate_outbound_host(
            host,
            port,
            resolve_dns=True,
            require_dns=True,
            dns_resolver=self.dns_resolver,
        )
        upstream = self._effective_upstream_proxy(host, scheme)
        last_err: Exception | None = None
        for ip in ips:
            try:
                if upstream:
                    return _open_upstream_proxy_tunnel(
                        upstream,
                        ip,
                        port,
                        timeout=self.timeout,
                        self_port=self.port,
                    )
                return socket.create_connection((ip, port), timeout=self.timeout)
            except PermissionError:
                raise
            except (OSError, ssl.SSLError) as exc:
                last_err = exc
        raise last_err or OSError(f"Could not connect to {host}:{port}")

    def _drain_pending(self, src: Any, dst: Any) -> str:
        """Drain buffered TLS/prefixed bytes not visible to OS select(). Returns 'eof' | 'drained' | 'none'."""
        pending_fn = getattr(src, "pending", None)
        if not callable(pending_fn):
            return "none"
        drained = False
        while pending_fn() > 0:
            data = src.recv(65536)
            if not data:
                return "eof"
            dst.sendall(data)
            drained = True
        return "drained" if drained else "none"

    def _relay_bidirectional(self, client: Any, remote: Any) -> None:
        sockets = [client, remote]
        try:
            while not self._stop_event.is_set():
                # Drain buffered bytes inside ssl.SSLSocket / _PrefixedSocket before blocking on select().
                r_state = self._drain_pending(remote, client)
                if r_state == "eof":
                    return
                c_state = self._drain_pending(client, remote)
                if c_state == "eof":
                    return
                if r_state == "drained" or c_state == "drained":
                    continue
                readable, _, exceptional = select.select(sockets, [], sockets, 1.0)
                if exceptional:
                    break
                for src in readable:
                    dst = remote if src is client else client
                    is_tls_sock = isinstance(src, ssl.SSLSocket) or bool(getattr(src, "is_tls", False))
                    prev_timeout = src.gettimeout() if is_tls_sock else None
                    try:
                        if is_tls_sock:
                            src.settimeout(0.0)
                        data = src.recv(65536)
                    except (ssl.SSLWantReadError, ssl.SSLWantWriteError, BlockingIOError):
                        continue
                    finally:
                        if is_tls_sock:
                            try:
                                src.settimeout(prev_timeout)
                            except OSError:
                                pass
                    if not data:
                        return
                    dst.sendall(data)
                    if self._drain_pending(src, dst) == "eof":
                        return
        except (OSError, ssl.SSLError):
            pass

    def _read_http_head(self, sock: socket.socket, *, max_bytes: int = 65536) -> tuple[bytes, bytes]:
        buf = bytearray()
        while b"\r\n\r\n" not in buf:
            chunk = sock.recv(4096)
            if not chunk:
                break
            buf.extend(chunk)
            if len(buf) > max_bytes:
                raise ValueError("HTTP header block too large.")
        sep = buf.find(b"\r\n\r\n")
        if sep == -1:
            return bytes(buf), b""
        return bytes(buf[:sep]), bytes(buf[sep + 4 :])

    def _handle_client(self, client: socket.socket) -> None:
        remote: socket.socket | None = None
        try:
            client.settimeout(self.timeout)
            head_bytes, leftover = self._read_http_head(client)
            if not head_bytes:
                return
            lines = head_bytes.decode("latin-1", errors="replace").split("\r\n")
            req_line = lines[0].strip()
            parts = req_line.split()
            if len(parts) < 3:
                self._send_error(client, 400, "Bad Request", "Malformed HTTP request line.")
                return
            method, target, version = parts[0].upper(), parts[1], parts[2]

            if method == "CONNECT":
                if target.startswith("["):
                    m = re.match(r"^\[([^\]]+)\]:(\d+)$", target)
                    if not m:
                        self._send_error(client, 400, "Bad Request", "Invalid IPv6 CONNECT target.")
                        return
                    host, port = m.group(1), int(m.group(2))
                elif ":" in target:
                    host, port_s = target.rsplit(":", 1)
                    if not port_s.isdigit():
                        self._send_error(client, 400, "Bad Request", "Invalid CONNECT port.")
                        return
                    port = int(port_s)
                else:
                    host, port = target, 443

                try:
                    remote = self._connect_validated(host, port)
                except PermissionError as exc:
                    self._record_block(str(exc))
                    self._send_error(client, 403, "Forbidden", f"Blocked by SSRF egress guard: {exc}")
                    return
                except Exception as exc:
                    self._send_error(client, 502, "Bad Gateway", f"Upstream connect failed: {exc}")
                    return

                client.sendall(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                if leftover:
                    remote.sendall(leftover)
                self._relay_bidirectional(client, remote)
                return

            try:
                parsed = urlsplit(target)
                if parsed.scheme.lower() != "http":
                    raise PermissionError(f"Blocked non-HTTP proxy scheme: {parsed.scheme!r}")
                validate_outbound_url(
                    target,
                    resolve_dns=False,
                )
                host = parsed.hostname or ""
                port = parsed.port or 80
                remote = self._connect_validated(host, port, scheme="http")
            except PermissionError as exc:
                self._record_block(str(exc))
                self._send_error(client, 403, "Forbidden", f"Blocked by SSRF egress guard: {exc}")
                return
            except Exception as exc:
                self._send_error(client, 502, "Bad Gateway", f"Upstream connect failed: {exc}")
                return

            rel_path = parsed.path or "/"
            if parsed.query:
                rel_path = f"{rel_path}?{parsed.query}"

            out_headers: list[str] = [f"{method} {rel_path} {version}"]
            has_host = False
            content_len = 0
            for hdr_line in lines[1:]:
                if ":" not in hdr_line:
                    continue
                k, v = hdr_line.split(":", 1)
                kl = k.strip().lower()
                if kl in {"proxy-connection", "proxy-authorization", "connection"}:
                    continue
                if kl == "host":
                    has_host = True
                if kl == "content-length":
                    try:
                        content_len = max(0, int(v.strip()))
                    except ValueError:
                        content_len = 0
                out_headers.append(f"{k.strip()}: {v.strip()}")
            if not has_host:
                out_headers.append(f"Host: {parsed.netloc}")
            out_headers.append("Connection: close")
            remote.sendall(("\r\n".join(out_headers) + "\r\n\r\n").encode("latin-1"))

            if leftover:
                remote.sendall(leftover)
            remaining = max(0, content_len - len(leftover))
            while remaining > 0:
                chunk = client.recv(min(65536, remaining))
                if not chunk:
                    break
                remote.sendall(chunk)
                remaining -= len(chunk)

            resp_head, resp_body_prefix = self._read_http_head(remote)
            if not resp_head:
                return
            resp_lines = resp_head.decode("latin-1", errors="replace").split("\r\n")
            status_parts = resp_lines[0].split()
            status_code = int(status_parts[1]) if len(status_parts) >= 2 and status_parts[1].isdigit() else 200
            if status_code in {301, 302, 303, 307, 308}:
                for rl in resp_lines[1:]:
                    if rl.lower().startswith("location:"):
                        loc = rl.split(":", 1)[1].strip()
                        next_url = urljoin(target, loc)
                        try:
                            validate_outbound_url(
                                next_url,
                                resolve_dns=True,
                                require_dns=False,
                                dns_resolver=self.dns_resolver,
                            )
                        except PermissionError as exc:
                            self._record_block(f"Redirect blocked ({exc})")
                            self._send_error(
                                client, 403, "Forbidden", f"Blocked SSRF redirect target: {exc}"
                            )
                            return
                        break

            client.sendall(resp_head + b"\r\n\r\n")
            if resp_body_prefix:
                client.sendall(resp_body_prefix)
            while True:
                data = remote.recv(65536)
                if not data:
                    break
                client.sendall(data)
        except Exception:
            pass
        finally:
            if remote is not None:
                try:
                    remote.close()
                except Exception:
                    pass
            try:
                client.close()
            except Exception:
                pass


def redact_host_paths(
    text: str,
    *,
    cache_dir: Path | None = None,
    allowed_media_dirs: tuple[Path, ...] = (),
) -> str:
    """Redact known server directories and any remaining Windows/POSIX host absolute paths (including spaces)."""
    if not text:
        return text
    out = text
    if cache_dir is not None:
        for variant in {str(cache_dir), cache_dir.as_posix()}:
            if variant:
                out = out.replace(variant, "<cache>")
    for allowed in allowed_media_dirs:
        for variant in {str(allowed), allowed.as_posix()}:
            if variant:
                out = out.replace(variant, "<media>")
    out = _QUOTED_WIN_PATH_RE.sub(lambda m: f"{m.group('q')}<host-path>{m.group('q')}", out)
    out = _QUOTED_POSIX_PATH_RE.sub(lambda m: f"{m.group('q')}<host-path>{m.group('q')}", out)
    out = _WIN_UNC_PATH_RE.sub("<host-path>", out)
    out = _WIN_DRIVE_BS_RE.sub("<host-path>", out)
    out = _WIN_DRIVE_FS_RE.sub("<host-path>", out)
    out = _POSIX_ABS_PATH_RE.sub("<host-path>", out)
    return out


def is_path_within_allowed_dirs(path: Path, allowed_media_dirs: tuple[Path, ...]) -> bool:
    """Return True if resolved `path` is inside at least one resolved allowed directory."""
    if not allowed_media_dirs:
        return True
    resolved = path.expanduser().resolve(strict=False)
    for allowed in allowed_media_dirs:
        allowed_resolved = allowed.expanduser().resolve(strict=False)
        if resolved.is_relative_to(allowed_resolved):
            return True
    return False


def validate_source_access(
    source: str,
    *,
    allow_local_files: bool,
    allowed_media_dirs: tuple[Path, ...] = (),
    resolve_url_dns: bool = True,
    dns_resolver: DnsResolver | None = None,
) -> tuple[str, Path | None]:
    """Validate and classify a video source before any filesystem read, hash, or network call."""
    text = (source or "").strip()
    if not text:
        raise ValueError("source must be a non-empty local video path or http(s) URL.")

    scheme_match = _URL_SCHEME_RE.match(text)
    if scheme_match:
        validate_outbound_url(
            text,
            resolve_dns=resolve_url_dns,
            dns_resolver=dns_resolver,
        )
        return "url", None

    if not allow_local_files:
        raise PermissionError(
            "Local file access is disabled in this server mode. Provide an http(s) video URL, "
            "or start the server with --allowed-media-dir <dir> (or VIDEO_MCP_ALLOWED_MEDIA_DIRS) "
            "to explicitly grant read access to specific directories."
        )

    resolved = Path(text).expanduser().resolve(strict=False)
    if allowed_media_dirs and not is_path_within_allowed_dirs(resolved, allowed_media_dirs):
        raise PermissionError(
            f"Access denied: local path is outside allowed media directories ({len(allowed_media_dirs)} configured)."
        )

    if not resolved.is_file():
        raise FileNotFoundError(f"Local video file does not exist: {resolved}")

    return "local", resolved

"""Lightweight single-user OAuth 2.1 provider implementing MCP / OpenAI Plugins auth spec.

Implements:
- RFC 9728 Protected Resource Metadata (`/.well-known/oauth-protected-resource`)
- RFC 8414 Authorization Server Metadata (`/.well-known/oauth-authorization-server`)
- RFC 7591 Dynamic Client Registration (`POST /oauth/register`) + optional predefined client
- Authorization Code + mandatory PKCE S256 (`GET/POST /oauth/authorize`)
- Token issuance + `offline_access` refresh token rotation (`POST /oauth/token`)
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import math
import secrets
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from .cache import file_lock
from .gemini_profiles import atomic_json

ACCESS_TTL_SEC = 3600
REFRESH_TTL_SEC = 30 * 24 * 3600
AUTH_CODE_TTL_SEC = 300
CSRF_TTL_SEC = 600
SUPPORTED_SCOPES = ["mcp:tools", "offline_access"]

def _sha256_hex(value: str) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


def verify_pkce_s256(code_verifier: str, code_challenge: str) -> bool:
    if not code_verifier or not code_challenge:
        return False
    digest = hashlib.sha256(code_verifier.encode("ascii")).digest()
    computed = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return hmac.compare_digest(computed, code_challenge.strip())


def _is_valid_redirect_uri(uri: str) -> bool:
    if "#" in uri or "\\" in uri or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in uri):
        return False
    try:
        parts = urlsplit(uri)
        host = parts.hostname
        parts.port  # Validate a supplied port.
    except ValueError:
        return False
    if not host or parts.username is not None or parts.password is not None:
        return False
    return parts.scheme == "https" or (parts.scheme == "http" and host in {"localhost", "127.0.0.1", "::1"})


def _append_query_params(url: str, extra: dict[str, str]) -> str:
    parts = urlsplit(url)
    query_items = list(parse_qsl(parts.query, keep_blank_values=True))
    for k, v in extra.items():
        if v:
            query_items.append((k, v))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, urlencode(query_items), parts.fragment))


@dataclass
class OAuthClient:
    client_id: str
    client_name: str
    redirect_uris: list[str]
    auth_method: str = "none"
    cred_hash: str = ""
    created_at: float = field(default_factory=time.time)


@dataclass
class AuthCodeRecord:
    code_hash: str
    client_id: str
    redirect_uri: str
    code_challenge: str
    scope: str
    resource: str
    expires_at: float


@dataclass
class SessionGrantRecord:
    digest: str
    client_id: str
    scope: str
    resource: str
    expires_at: float
    kind: str  # "access" | "refresh"


class OAuthStateWriteError(RuntimeError):
    """The provider could not commit a registration or a token exchange."""


class SingleUserOAuthProvider:
    """Persistent single-user OAuth 2.1 authorization server for self-hosted ChatGPT MCP."""

    def __init__(
        self,
        *,
        public_base_url: str,
        mcp_path: str,
        admin_passphrase: str,
        state_path: Path,
        static_client_id: str = "",
        static_client_cred: str = "",
        static_redirect_uri: str = "",
    ) -> None:
        base = public_base_url.strip().rstrip("/")
        if not base:
            raise ValueError("public_base_url is required for OAuth mode.")
        if not admin_passphrase or not admin_passphrase.strip():
            raise ValueError("admin_passphrase is required for OAuth mode.")

        self.public_base_url = base
        self.mcp_path = "/" + mcp_path.strip().lstrip("/")
        self.resource_url = f"{self.public_base_url}{self.mcp_path}"
        self.protected_resource_metadata_url = f"{self.public_base_url}/.well-known/oauth-protected-resource"
        self._pass_hash = _sha256_hex(admin_passphrase.strip())
        self.state_path = state_path
        self._static_client_id = static_client_id.strip()
        self._static_redirect_uri = static_redirect_uri
        if self._static_client_id and not _is_valid_redirect_uri(static_redirect_uri):
            raise ValueError("A static OAuth client requires a valid registered redirect URI.")
        self._static_cred_hash = _sha256_hex(static_client_cred.strip()) if static_client_cred.strip() else ""

        self._clients: dict[str, OAuthClient] = {}
        self._auth_codes: dict[str, AuthCodeRecord] = {}
        self._grants: dict[str, SessionGrantRecord] = {}
        self._csrf_nonces: dict[str, float] = {}
        self._load_state()

    def _load_state(self) -> None:
        try:
            data = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(data["clients"], dict) or not isinstance(data["grants"], dict):
                raise ValueError
            clients = {}
            for cid, raw in data["clients"].items():
                client = OAuthClient(**raw)
                if (not cid or client.client_id != cid or not isinstance(client.client_name, str)
                        or not isinstance(client.redirect_uris, list) or not client.redirect_uris
                        or not all(isinstance(u, str) and _is_valid_redirect_uri(u) for u in client.redirect_uris)
                        or raw["auth_method"] not in {"none", "client_secret_post", "client_secret_basic"}
                        or not isinstance(raw["cred_hash"], str)
                        or bool(client.cred_hash) != (client.auth_method != "none")
                        or not math.isfinite(client.created_at)):
                    raise ValueError
                clients[cid] = client
            now = time.time()
            grants = {}
            for digest, raw in data["grants"].items():
                rec = SessionGrantRecord(**raw)
                if (not digest or rec.digest != digest or rec.kind not in {"access", "refresh"}
                        or not all(isinstance(v, str) for v in (rec.client_id, rec.resource, rec.scope))
                        or not math.isfinite(rec.expires_at)):
                    raise ValueError
                if rec.expires_at > now:
                    grants[digest] = rec
        except FileNotFoundError:
            return  # Only a missing file is an empty first installation.
        except OSError:
            raise ValueError("Cannot read OAuth state. Restore access and restart without resetting it.") from None
        except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
            raise ValueError("Invalid OAuth state. Restore a trusted matching copy and restart.") from None
        self._clients, self._grants = clients, grants

    def _commit_state(self, clients: dict[str, OAuthClient], grants: dict[str, SessionGrantRecord]) -> None:
        # A later registration must never publish grants from a failed exchange.
        now = time.time()
        active = {k: v for k, v in grants.items() if v.expires_at > now}
        payload = {
            "clients": {k: asdict(v) for k, v in clients.items()},
            "grants": {k: asdict(v) for k, v in active.items()},
        }
        try:
            with file_lock(self.state_path.with_suffix(".os-lock")):
                atomic_json(self.state_path, payload)
                self._clients, self._grants = clients, active
        except OSError:
            raise OAuthStateWriteError("Cannot save OAuth state. Restore write access and retry.") from None

    def protected_resource_metadata(self) -> dict[str, Any]:
        return {
            "resource": self.resource_url,
            "authorization_servers": [self.public_base_url],
            "bearer_methods_supported": ["header"],
            "scopes_supported": list(SUPPORTED_SCOPES),
        }

    def authorization_server_metadata(self) -> dict[str, Any]:
        return {
            "issuer": self.public_base_url,
            "authorization_endpoint": f"{self.public_base_url}/oauth/authorize",
            "token_endpoint": f"{self.public_base_url}/oauth/token",
            "registration_endpoint": f"{self.public_base_url}/oauth/register",
            "response_types_supported": ["code"],
            "grant_types_supported": ["authorization_code", "refresh_token"],
            "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
            "code_challenge_methods_supported": ["S256"],
            "scopes_supported": list(SUPPORTED_SCOPES),
        }

    def www_authenticate_header(self) -> str:
        return f'Bearer resource_metadata="{self.protected_resource_metadata_url}"'

    def verify_admin_passphrase(self, raw_val: str) -> bool:
        val = (raw_val or "").strip()
        if not val:
            return False
        return hmac.compare_digest(_sha256_hex(val), self._pass_hash)

    def register_client(self, payload: dict[str, Any]) -> dict[str, Any]:
        redirect_uris = payload.get("redirect_uris")
        if not isinstance(redirect_uris, list) or not redirect_uris:
            raise ValueError("redirect_uris must be a non-empty list.")
        clean_uris: list[str] = []
        for u in redirect_uris:
            if not isinstance(u, str) or not _is_valid_redirect_uri(u):
                raise ValueError(f"Invalid redirect_uri: {u!r}")
            clean_uris.append(u.strip())

        client_name = str(payload.get("client_name") or "MCP Client").strip()[:120]
        auth_method = str(payload.get("token_endpoint_auth_method") or "none").strip()
        if auth_method not in {"none", "client_secret_post", "client_secret_basic"}:
            auth_method = "none"

        client_id = f"mcp_{secrets.token_hex(12)}"
        raw_cred = ""
        cred_hash = ""
        if auth_method != "none":
            raw_cred = secrets.token_urlsafe(32)
            cred_hash = _sha256_hex(raw_cred)

        now = time.time()
        client = OAuthClient(
            client_id=client_id,
            client_name=client_name,
            redirect_uris=clean_uris,
            auth_method=auth_method,
            cred_hash=cred_hash,
            created_at=now,
        )
        self._commit_state({**self._clients, client_id: client}, self._grants)

        resp: dict[str, Any] = {
            "client_id": client_id,
            "client_name": client_name,
            "redirect_uris": clean_uris,
            "grant_types": ["authorization_code", "refresh_token"],
            "response_types": ["code"],
            "token_endpoint_auth_method": auth_method,
            "client_id_issued_at": int(now),
        }
        if raw_cred:
            resp["client_secret"] = raw_cred
            resp["client_secret_expires_at"] = 0
        return resp

    def _resolve_client(self, client_id: str, redirect_uri: str | None = None) -> OAuthClient:
        cid = (client_id or "").strip()
        if cid in self._clients:
            client = self._clients[cid]
            if redirect_uri is not None and (not _is_valid_redirect_uri(redirect_uri) or redirect_uri not in client.redirect_uris):
                raise ValueError("redirect_uri is not registered for this client_id.")
            return client

        if self._static_client_id and hmac.compare_digest(cid, self._static_client_id):
            if redirect_uri is not None and redirect_uri != self._static_redirect_uri:
                raise ValueError("Invalid redirect_uri for static client.")
            return OAuthClient(
                client_id=self._static_client_id,
                client_name="Predefined MCP Client",
                redirect_uris=[self._static_redirect_uri],
                auth_method="client_secret_post" if self._static_cred_hash else "none",
                cred_hash=self._static_cred_hash,
            )

        raise ValueError(f"Unknown client_id: {cid!r}")

    def _issue_csrf_nonce(self) -> str:
        now = time.time()
        self._csrf_nonces = {k: exp for k, exp in self._csrf_nonces.items() if exp > now}
        nonce = secrets.token_urlsafe(24)
        self._csrf_nonces[nonce] = now + CSRF_TTL_SEC
        return nonce

    def _consume_csrf_nonce(self, nonce: str) -> bool:
        now = time.time()
        exp = self._csrf_nonces.pop((nonce or "").strip(), None)
        return exp is not None and exp > now

    def _normalize_resource(self, raw: str) -> str:
        return (raw or "").strip().rstrip("/")

    def _validate_requested_resource(self, raw: str) -> str:
        target = self._normalize_resource(raw) if (raw or "").strip() else self._normalize_resource(self.resource_url)
        expected = self._normalize_resource(self.resource_url)
        if target != expected:
            raise ValueError(f"Requested resource {target!r} does not match this MCP resource server {expected!r}.")
        return expected

    def _validate_requested_scopes(self, raw_scope: str) -> str:
        requested = [s for s in (raw_scope or "").strip().split() if s]
        if not requested:
            return " ".join(SUPPORTED_SCOPES)
        supported = set(SUPPORTED_SCOPES)
        granted: list[str] = []
        for s in requested:
            if s in supported and s not in granted:
                granted.append(s)
        if not granted:
            raise ValueError(
                f"No supported scopes in request {raw_scope!r}. Supported: {', '.join(SUPPORTED_SCOPES)}."
            )
        return " ".join(granted)

    def validate_authorize_params(self, params: dict[str, str]) -> tuple[OAuthClient, dict[str, str]]:
        if params.get("response_type") != "code":
            raise ValueError("Only response_type=code is supported.")
        client_id = params.get("client_id", "").strip()
        redirect_uri = params.get("redirect_uri", "")
        code_challenge = params.get("code_challenge", "").strip()
        method = params.get("code_challenge_method", "").strip()
        if method != "S256" or not code_challenge:
            raise ValueError("PKCE with code_challenge_method=S256 is required.")
        client = self._resolve_client(client_id, redirect_uri=redirect_uri)
        resource = self._validate_requested_resource(params.get("resource", ""))
        scope = self._validate_requested_scopes(params.get("scope", ""))
        clean = {
            "client_id": client.client_id,
            "redirect_uri": redirect_uri,
            "state": params.get("state", ""),
            "scope": scope,
            "code_challenge": code_challenge,
            "code_challenge_method": "S256",
            "resource": resource,
        }
        return client, clean

    def render_authorize_page(self, params: dict[str, str], *, error_message: str = "") -> str:
        client, clean = self.validate_authorize_params(params)
        csrf = self._issue_csrf_nonce()
        hidden_inputs = "\n".join(
            f'<input type="hidden" name="{html.escape(k)}" value="{html.escape(v)}" />'
            for k, v in [
                ("response_type", "code"),
                ("client_id", clean["client_id"]),
                ("redirect_uri", clean["redirect_uri"]),
                ("state", clean["state"]),
                ("scope", clean["scope"]),
                ("code_challenge", clean["code_challenge"]),
                ("code_challenge_method", "S256"),
                ("resource", clean["resource"]),
                ("csrf_nonce", csrf),
            ]
        )
        err_html = f'<p class="err">{html.escape(error_message)}</p>' if error_message else ""
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>Authorize VidInspect MCP</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#0f1117; color:#e6edf3; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:16px; }}
  .card {{ background:#161b22; border:1px solid #30363d; border-radius:12px; padding:24px; max-width:420px; width:100%; box-shadow:0 12px 32px rgba(0,0,0,.45); }}
  h1 {{ font-size:20px; margin:0 0 8px; }}
  p {{ color:#8b949e; font-size:14px; line-height:1.5; }}
  code {{ background:#0d1117; padding:2px 6px; border-radius:4px; color:#79c0ff; }}
  label {{ display:block; margin:16px 0 6px; font-size:14px; }}
  input {{ width:100%; box-sizing:border-box; padding:10px 12px; border-radius:8px; border:1px solid #30363d; background:#0d1117; color:#e6edf3; font-size:15px; }}
  .actions {{ display:flex; gap:10px; margin-top:18px; }}
  button {{ flex:1; padding:10px 14px; border-radius:8px; border:0; font-weight:600; cursor:pointer; font-size:14px; }}
  .approve {{ background:#238636; color:#fff; }}
  .deny {{ background:#21262d; color:#c9d1d9; border:1px solid #30363d; }}
  .err {{ color:#ff7b72; background:rgba(248,81,73,.12); padding:8px 10px; border-radius:8px; }}
</style>
</head>
<body>
  <div class="card">
    <h1>授权访问 VidInspect MCP</h1>
    <p>客户端 <code>{html.escape(client.client_name)}</code> 请求连接你的视频解析 MCP 服务。</p>
    <p>权限范围：<code>{html.escape(clean["scope"])}</code></p>
    {err_html}
    <form method="post" action="/oauth/authorize">
      {hidden_inputs}
      <label for="pw">管理口令（VIDEO_MCP_OAUTH_PASSCODE）</label>
      <input id="pw" type="password" name="passcode" required autofocus />
      <div class="actions">
        <button class="deny" type="submit" name="decision" value="deny" formnovalidate>拒绝</button>
        <button class="approve" type="submit" name="decision" value="approve">确认授权</button>
      </div>
    </form>
  </div>
</body>
</html>"""

    def handle_authorize_submit(self, form: dict[str, str]) -> tuple[int, str, str]:
        """Process authorization POST. Returns (status, redirect_url_or_empty, html_body_or_empty)."""
        _, clean = self.validate_authorize_params(form)
        if not self._consume_csrf_nonce(form.get("csrf_nonce", "")):
            return 400, "", self.render_authorize_page(form, error_message="表单已过期，请重新输入口令授权。")

        if form.get("decision") == "deny":
            target = _append_query_params(
                clean["redirect_uri"],
                {"error": "access_denied", "state": clean["state"]},
            )
            return 302, target, ""

        supplied_pw = (form.get("passcode") or form.get("password") or "").strip()
        if not hmac.compare_digest(_sha256_hex(supplied_pw), self._pass_hash):
            return 401, "", self.render_authorize_page(form, error_message="管理口令不正确，请重试。")

        raw_code = secrets.token_urlsafe(32)
        code_hash = _sha256_hex(raw_code)
        self._auth_codes[code_hash] = AuthCodeRecord(
            code_hash=code_hash,
            client_id=clean["client_id"],
            redirect_uri=clean["redirect_uri"],
            code_challenge=clean["code_challenge"],
            scope=clean["scope"],
            resource=clean["resource"],
            expires_at=time.time() + AUTH_CODE_TTL_SEC,
        )
        target = _append_query_params(
            clean["redirect_uri"],
            {"code": raw_code, "state": clean["state"]},
        )
        return 302, target, ""

    def _authenticate_token_client(self, client: OAuthClient, *, client_cred: str = "") -> None:
        if client.auth_method == "none":
            return
        if not client_cred or not hmac.compare_digest(_sha256_hex(client_cred), client.cred_hash):
            raise PermissionError("Invalid client credential.")

    def _issue_grant_pair(
        self, *, client_id: str, scope: str, resource: str, include_refresh: bool,
        replace_refresh: str | None = None,
    ) -> dict[str, Any]:
        grants = self._grants.copy()
        if replace_refresh is not None:
            del grants[replace_refresh]
        now = time.time()
        access_val = f"gvm_at_{secrets.token_urlsafe(32)}"
        access_digest = _sha256_hex(access_val)
        grants[access_digest] = SessionGrantRecord(
            digest=access_digest,
            client_id=client_id,
            scope=scope,
            resource=resource,
            expires_at=now + ACCESS_TTL_SEC,
            kind="access",
        )
        result: dict[str, Any] = {
            "access_token": access_val,
            "token_type": "Bearer",
            "expires_in": ACCESS_TTL_SEC,
            "scope": scope,
        }
        if include_refresh:
            refresh_val = f"gvm_rt_{secrets.token_urlsafe(36)}"
            refresh_digest = _sha256_hex(refresh_val)
            grants[refresh_digest] = SessionGrantRecord(
                digest=refresh_digest,
                client_id=client_id,
                scope=scope,
                resource=resource,
                expires_at=now + REFRESH_TTL_SEC,
                kind="refresh",
            )
            result["refresh_token"] = refresh_val
        self._commit_state(self._clients, grants)
        return result

    def exchange_token(
        self,
        form: dict[str, str],
        *,
        basic_client_id: str = "",
        basic_client_cred: str = "",
    ) -> dict[str, Any]:
        grant_type = form.get("grant_type", "").strip()
        client_id = (form.get("client_id") or basic_client_id).strip()
        client_cred = (form.get("client_secret") or basic_client_cred).strip()

        if grant_type == "authorization_code":
            raw_code = form.get("code", "").strip()
            redirect_uri = form.get("redirect_uri", "")
            code_verifier = form.get("code_verifier", "").strip()
            code_rec = self._auth_codes.pop(_sha256_hex(raw_code), None)
            if code_rec is None or code_rec.expires_at <= time.time():
                raise PermissionError("Invalid or expired authorization code.")

            cid = client_id or code_rec.client_id
            if cid != code_rec.client_id:
                raise PermissionError("client_id mismatch for authorization code.")
            if redirect_uri != code_rec.redirect_uri:
                raise PermissionError("redirect_uri mismatch for authorization code.")

            client = self._resolve_client(cid)
            self._authenticate_token_client(client, client_cred=client_cred)

            if not verify_pkce_s256(code_verifier, code_rec.code_challenge):
                raise PermissionError("PKCE code_verifier verification failed.")

            req_resource = form.get("resource", "").strip()
            expected_res = self._normalize_resource(self.resource_url)
            if req_resource and self._normalize_resource(req_resource) != expected_res:
                raise PermissionError("Requested resource does not match this MCP resource server.")
            if self._normalize_resource(code_rec.resource) != expected_res:
                raise PermissionError("Authorized resource does not match this MCP resource server.")

            scopes = set(code_rec.scope.split())
            include_refresh = "offline_access" in scopes or not scopes
            try:
                return self._issue_grant_pair(
                    client_id=cid,
                    scope=code_rec.scope,
                    resource=expected_res,
                    include_refresh=include_refresh,
                )
            except OAuthStateWriteError:
                # This validated code has not issued a grant. Keep its original expiry.
                self._auth_codes[code_rec.code_hash] = code_rec
                raise

        if grant_type == "refresh_token":
            raw_refresh = form.get("refresh_token", "").strip()
            refresh_digest = _sha256_hex(raw_refresh)
            rec = self._grants.get(refresh_digest)
            if rec is None or rec.kind != "refresh" or rec.expires_at <= time.time():
                raise PermissionError("Invalid or expired refresh grant.")

            cid = client_id or rec.client_id
            if cid != rec.client_id:
                raise PermissionError("client_id mismatch for refresh grant.")

            expected_res = self._normalize_resource(self.resource_url)
            req_resource = form.get("resource", "").strip()
            if req_resource and self._normalize_resource(req_resource) != expected_res:
                raise PermissionError("Requested resource does not match this MCP resource server.")
            if self._normalize_resource(rec.resource) != expected_res:
                raise PermissionError("Refresh grant resource does not match this MCP resource server.")

            granted_scopes = rec.scope
            req_scope = form.get("scope", "").strip()
            if req_scope:
                orig_set = set(rec.scope.split())
                req_list = [s for s in req_scope.split() if s]
                if not req_list or not set(req_list).issubset(orig_set):
                    raise PermissionError("Requested refresh scope exceeds originally granted scope.")
                granted_scopes = " ".join(dict.fromkeys(req_list))

            client = self._resolve_client(cid)
            self._authenticate_token_client(client, client_cred=client_cred)

            return self._issue_grant_pair(
                client_id=cid,
                scope=granted_scopes,
                resource=expected_res,
                include_refresh=True,
                replace_refresh=refresh_digest,
            )

        raise ValueError(f"Unsupported grant_type: {grant_type!r}")

    def verify_access_token_detailed(
        self,
        raw_val: str,
        *,
        required_scope: str = "mcp:tools",
        expected_resource: str | None = None,
    ) -> tuple[bool, str]:
        """Validate access grant existence, expiry, resource audience, and required scope."""
        if not raw_val:
            return False, "missing_token"
        rec = self._grants.get(_sha256_hex(raw_val.strip()))
        if rec is None or rec.kind != "access":
            return False, "invalid_token"
        if rec.expires_at <= time.time():
            self._grants.pop(rec.digest, None)
            return False, "expired_token"
        target_res = self._normalize_resource(expected_resource or self.resource_url)
        if self._normalize_resource(rec.resource) != target_res:
            return False, "invalid_audience"
        if required_scope:
            scopes = set(rec.scope.split())
            if required_scope not in scopes:
                return False, "insufficient_scope"
        return True, "ok"

    def verify_access_token(
        self,
        raw_val: str,
        *,
        required_scope: str = "mcp:tools",
        expected_resource: str | None = None,
    ) -> bool:
        ok, _ = self.verify_access_token_detailed(
            raw_val,
            required_scope=required_scope,
            expected_resource=expected_resource,
        )
        return ok

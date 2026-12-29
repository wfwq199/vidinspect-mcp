"""Real SDK OAuth, trusted loopback TLS relay, independent backend & restart boundaries."""
import asyncio
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import secrets
import socket
import ssl
import subprocess
import sys
import time
from urllib.parse import parse_qs, urlsplit

from cryptography import x509
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import ed25519
import httpx2
import pytest
from mcp import ClientSession
from mcp.client.auth import OAuthClientProvider
from mcp.client.streamable_http import streamable_http_client
from mcp.shared.auth import AuthorizationCodeResult, OAuthClientMetadata

from test_chat_routes import BV, URL
from test_public_bv import clips
from video_mcp.chat_check import bounded_check

HOST = "127.0.0.1"
QA = Path(__file__).resolve().parents[2] / "qa"


def reserve():
    sock = socket.socket()
    sock.bind((HOST, 0))
    return sock


def certificate(root):
    key = ed25519.Ed25519PrivateKey.generate()
    name = x509.Name([x509.NameAttribute(x509.oid.NameOID.COMMON_NAME, HOST)])
    now = datetime.now(timezone.utc)
    cert = (x509.CertificateBuilder().issuer_name(name).subject_name(name).public_key(key.public_key())
            .serial_number(x509.random_serial_number()).not_valid_before(now - timedelta(minutes=5))
            .not_valid_after(now + timedelta(hours=1))
            .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ipaddress.ip_address(HOST))]), critical=False)
            .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True).sign(key, None))
    (root / "tls.pem").write_bytes(cert.public_bytes(serialization.Encoding.PEM))
    (root / "key.pem").write_bytes(key.private_bytes(serialization.Encoding.PEM,
                                  serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(root / "tls.pem", root / "key.pem")
    return context


class Storage:
    tokens = info = None

    async def get_tokens(self):
        return self.tokens

    async def set_tokens(self, tokens):
        self.tokens = tokens

    async def get_client_info(self):
        return self.info

    async def set_client_info(self, info):
        self.info = info


@asynccontextmanager
async def sdk(url, context=None, auth=None):
    async with httpx2.AsyncClient(verify=context or True, auth=auth, trust_env=False, timeout=25) as http:
        async with streamable_http_client(url, http_client=http) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                yield session


async def live(root, password, mode, loopback):
    tls = certificate(root)
    trust = ssl.create_default_context(cafile=str(root / "tls.pem"))
    with reserve() as a, reserve() as b, reserve() as c:
        port, backend, local = (s.getsockname()[1] for s in (a, b, c))
    origin = f"https://{HOST}:{port}"
    resource = "/tools/chat" if mode == "explicit" else "/mcp"
    endpoint = origin + resource
    connections = set()
    log = root / "private-test.log"
    env = {k: v for k, v in os.environ.items() if not k.startswith(("VIDEO_MCP_", "GEMINI_", "YTDLP_"))}
    env["PYTHONPATH"] = os.pathsep.join((str(QA), str(QA.parent / "mcp")))
    (root / ".env").write_text(
        f"VIDEO_MCP_CACHE_DIR=data\nVIDEO_MCP_PUBLIC_BASE_URL={origin}\n"
        f"VIDEO_MCP_OAUTH_PASSCODE={password}\nVIDEO_MCP_CHATGPT_DELIVERY={mode}\n", encoding="utf-8")

    async def relay(reader, writer):
        # Transparent HTTP/1.1 TLS termination. Never decode, persist or log the request.
        async def copy(src, dst):
            try:
                while data := await src.read(65536):
                    dst.write(data)
                    await dst.drain()
            finally:
                dst.close()
        task = asyncio.current_task()
        connections.add(task)
        try:
            upstream, out = await asyncio.open_connection(HOST, backend)
            await asyncio.gather(copy(reader, out), copy(upstream, writer), return_exceptions=True)
        finally:
            connections.discard(task)
            writer.close()

    async def stop_relay(listener):
        listener.close()
        await listener.wait_closed()
        active = list(connections)
        for task in active:
            task.cancel()
        await asyncio.gather(*active, return_exceptions=True)

    async def start_backend():
        with log.open("ab") as out:
            child = subprocess.Popen([sys.executable, "-B", str(QA / "chat_backend.py"), str(backend), str(local) if loopback else "", resource],
                                     cwd=root, env=env, stderr=out, stdout=out)
        try:
            deadline = time.monotonic() + 60
            while time.monotonic() < deadline:
                if child.poll() is not None:
                    raise RuntimeError("Test backend exited during startup")
                try:
                    reader, writer = await asyncio.open_connection(HOST, backend)
                    try:
                        # A TCP handshake can complete against a closing Windows socket.
                        # Only the new process's HTTP challenge establishes application readiness.
                        writer.write((f"GET {resource} HTTP/1.1\r\nHost: {HOST}:{port}\r\nConnection: close\r\n\r\n").encode())
                        await writer.drain()
                        response = await asyncio.wait_for(reader.readuntil(b"\r\n\r\n"), 3)
                        assert response.startswith(b"HTTP/1.1 401 ") and b"resource_metadata=" in response
                    finally:
                        writer.close()
                    return child
                except (OSError, asyncio.IncompleteReadError):
                    await asyncio.sleep(.1)
            raise TimeoutError("Test backend startup")
        except BaseException:
            child.terminate()
            child.wait()
            raise

    def stop_backend(proc):
        proc.terminate()
        proc.wait(10)

    store = Storage()
    logins = []
    private = [password, origin, str(root)]
    callback = None

    async def authorize(url):
        nonlocal callback
        logins.append(1)
        assert url.startswith(origin + "/oauth/authorize?")
        async with httpx2.AsyncClient(verify=trust, trust_env=False) as browser:
            page = await browser.get(url)
            assert page.status_code == 200
            fields = {k: v[0] for k, v in parse_qs(urlsplit(url).query).items()}
            fields.update(passcode=password, csrf_nonce=re.search(r'name="csrf_nonce" value="([^"]+)"', page.text)[1])
            granted = await browser.post(origin + "/oauth/authorize", data=fields, follow_redirects=False)
            assert granted.status_code == 302
            result = parse_qs(urlsplit(granted.headers["location"]).query)
            callback = AuthorizationCodeResult(code=result["code"][0], state=result["state"][0])
            private.extend([callback.code, fields["csrf_nonce"]])

    async def receive_code():
        return callback

    auth = OAuthClientProvider(endpoint, OAuthClientMetadata(redirect_uris=["http://127.0.0.1/callback"],
                               token_endpoint_auth_method="none", scope="mcp:tools offline_access"),
                               store, authorize, receive_code)

    async def inspect():
        async with sdk(endpoint, trust, auth) as session:
            names = {t.name for t in (await session.list_tools()).tools}
            assert names == {"inspect_video", "probe_video", "zoom_in_frames",
                             "get_video_analysis_progress", "read_timeline_chunk"}
            result = await session.call_tool("inspect_video", {"source": BV})
            assert not result.is_error
            data = json.loads(result.content[0].text)
            assert data["status"] == "media_ready"
            url = data["media_url"]
            assert url.startswith(origin + "/v/")
            private.extend([url.split("/")[-2], store.tokens.refresh_token, store.tokens.access_token])
            return url

    media = (root / "fixture.mp4").read_bytes()
    child = await start_backend()
    listener = None
    try:
        listener = await asyncio.start_server(relay, HOST, port, ssl=tls)
        ready = await asyncio.to_thread(bounded_check, origin, 15, mcp_path=resource)
        assert ready["ready"] == (mode != "off"), ready
        if mode == "explicit" and not loopback:
            for fmt in (["--json"], []):
                proc = await asyncio.to_thread(subprocess.run,
                    [sys.executable, "-B", "-m", "video_mcp.check_cli", "--check-chat", "--mcp-path", resource, *fmt],
                    cwd=root, env=env, capture_output=True, text=True, encoding="utf-8", timeout=25)
                assert proc.returncode == 0 and not proc.stderr
                assert not any(s in proc.stdout for s in (origin, password, "Users", "detail", "install_hint"))
                if fmt:
                    export = json.loads(proc.stdout)
                    assert export["chat"]["ready"] and len(export["chat"]["checks"]) == 4
                    assert all(set(dep) == {"name", "available"} for dep in export["dependencies"])
                else:
                    assert "READY" in proc.stdout and "401" in proc.stdout
        async with httpx2.AsyncClient(verify=trust, trust_env=False, timeout=15,
                                      limits=httpx2.Limits(max_keepalive_connections=0)) as client:
            assert (await client.get(endpoint)).status_code == 401
            if mode == "off":
                assert (await client.get(origin + "/settings")).status_code == 200
            else:
                for path in ["/", "/settings", "/upload/test", "/metrics", "/public-bv"]:
                    assert (await client.get(origin + path)).status_code == 404

            async def check_tools(session, *, dedicated):
                tools = (await session.list_tools()).tools
                assert len(tools) == (5 if dedicated else 8)
                if dedicated:
                    return
                error = await session.call_tool("inspect_video", {"source": BV, "engine": "chatgpt"})
                assert error.is_error and "disabled" in error.content[0].text
                report = json.loads((await session.call_tool("check_environment", {})).content[0].text)
                upload = await session.call_tool("create_video_upload", {})
                description = next(t.description for t in tools if t.name == "inspect_video")
                if mode != "off":
                    assert not report["security"]["upload_portal_enabled"]
                    assert not report["routing"]["settings_url"]
                    assert upload.is_error and "UPLOAD_PORTAL_UNAVAILABLE" in upload.content[0].text
                    assert "#ticket=" not in upload.content[0].text and "create_video_upload" not in description
                    return
                assert report["security"]["upload_portal_enabled"]
                assert report["routing"]["settings_url"] == origin + "/settings"
                data = json.loads(upload.content[0].text)
                page = data["upload_page_url"]
                assert page.startswith(origin + "/upload/") and (await client.get(page)).status_code == 200
                response = await client.post(page, headers={"X-Upload-Token": data["upload_ticket"],
                    "X-Owner-Passcode": password, "X-Filename": "video.mp4"}, content=media)
                assert response.status_code == 200
                status = await session.call_tool("get_video_upload_status", {"upload_id": data["upload_id"]})
                saved = json.loads(status.content[0].text)
                assert saved["ready"] and saved["source_ref"] == data["source_ref"]

            if loopback:
                async with sdk(f"http://{HOST}:{local}{resource}") as session:
                    await check_tools(session, dedicated=False)
                assert (await client.get(f"http://{HOST}:{local}/settings")).status_code == 404
            if mode != "default" or not loopback:
                async with sdk(endpoint, trust, auth) as session:
                    await check_tools(session, dedicated=mode != "off")
                return
            url = await inspect()
            bad = {"host": "denied.invalid"}
            for path in [url, endpoint, origin + "/.well-known/oauth-authorization-server"]:
                assert (await client.get(path, headers=bad)).status_code == 421
            head = await client.head(url)
            assert head.status_code == 200 and not head.content and int(head.headers["content-length"]) == len(media)
            assert head.headers["cache-control"] == "private, no-store"
            assert head.headers["referrer-policy"] == "no-referrer"
            assert (await client.post(url)).status_code == 405
            assert (await client.get(url + "?file=other")).status_code == 404
            for request, expected in [("bytes=0-31", media[:32]), ("bytes=-43", media[-43:]),
                                      ("bytes=39-", media[39:]), ("bytes=17-99999999", media[17:])]:
                response = await client.get(url, headers={"range": request})
                assert response.status_code == 206 and response.content == expected
            for invalid in ["items=1-2", "bytes=9-3", "bytes=-0", "bytes=0-2,4-5", "bytes=999999999-"]:
                assert (await client.get(url, headers={"range": invalid})).status_code == 416
            copies = await asyncio.gather(*(client.get(url) for _ in range(4)))
            digest = hashlib.sha256(media).digest()
            assert all(res.status_code == 200 and hashlib.sha256(res.content).digest() == digest for res in copies)

            await stop_relay(listener)
            listener = await asyncio.start_server(relay, HOST, port, ssl=tls)
            assert (await client.get(url)).content == media
            stop_backend(child)
            child = await start_backend()
            assert (await client.head(url)).status_code == 404
            second = await inspect()
            assert (await client.get(second)).content == media
            await stop_relay(listener)
            stop_backend(child)
            child = await start_backend()
            listener = await asyncio.start_server(relay, HOST, port, ssl=tls)
            assert (await client.head(second)).status_code == 404
            third = await inspect()
            assert (await client.get(third)).content == media
            old = store.tokens.refresh_token
            auth.context.token_expiry_time = time.time() - 1
            await inspect()
            assert old and old != store.tokens.refresh_token and len(logins) == 1
            replay = await client.post(origin + "/oauth/token",
                data={"grant_type": "refresh_token", "refresh_token": old, "client_id": store.info.client_id})
            assert replay.status_code == 400
            assert (root / "attempts").read_text().splitlines() == ["1"]
            # Drop a real tools/call connection while its worker is waiting. Other HTTPS requests still finish.
            reader, writer = await asyncio.open_connection(HOST, port, ssl=trust)
            body = json.dumps({"jsonrpc": "2.0", "id": 4, "method": "tools/call",
                               "params": {"name": "inspect_video", "arguments": {"source": URL + "?p=2"}}}).encode()
            writer.write((f"POST /mcp HTTP/1.1\r\nHost: {HOST}:{port}\r\nContent-Type: application/json\r\n"
                          f"Accept: application/json, text/event-stream\r\nAuthorization: Bearer {store.tokens.access_token}\r\n"
                          f"Content-Length: {len(body)}\r\n\r\n").encode() + body)
            await writer.drain()
            for _ in range(100):
                if len((root / "attempts").read_text().splitlines()) == 2:
                    break
                await asyncio.sleep(.05)
            assert len((root / "attempts").read_text().splitlines()) == 2
            assert (await client.head(third)).status_code == 200
            writer.transport.abort()
            (root / "release").touch()
            async with sdk(endpoint, trust, auth) as session:
                result = await session.call_tool("inspect_video", {"source": URL + "?p=2"})
                assert not result.is_error
            assert len((root / "attempts").read_text().splitlines()) == 2
            for path in (root / "data/public-bv").rglob("video_low.mp4"):
                replacement = path.with_suffix(".new")
                replacement.write_bytes(b"X" * len(media))
                os.replace(replacement, path)
            assert (await client.get(third)).status_code == 404
    finally:
        if listener:
            await stop_relay(listener)
        stop_backend(child)
    logs = log.read_text("utf-8", errors="replace")
    assert '"stage":"written"' in logs and '"cache_hit":true' in logs
    assert not any(secret and secret in logs for secret in private)
    assert "Traceback" not in logs and "Authorization:" not in logs and "video.mp4" not in logs
    assert not connections


@pytest.mark.parametrize("mode", ["off", "default", "explicit"])
@pytest.mark.parametrize("loopback", [True, False])
def test_authenticated_https_lifecycle(tmp_path, monkeypatch, clips, mode, loopback):
    (tmp_path / "fixture.mp4").write_bytes(clips["av"].read_bytes())
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "tls.pem"))
    asyncio.run(live(tmp_path, secrets.token_urlsafe(24), mode, loopback))

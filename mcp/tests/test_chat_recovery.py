"""Offline OAuth recovery, disconnects and delivery events. No real registrations."""
import asyncio
import base64
import hashlib
import json
from pathlib import Path
from unittest.mock import Mock
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest

from test_chat_routes import BV, invoke
from test_public_bv import setup_public, clips
from video_mcp import server, native_delivery
from video_mcp.http_app import VideoHttpASGIApp
from video_mcp.web_login import SingleUserOAuthProvider


def provider(path, password="test-only"):
    return SingleUserOAuthProvider(public_base_url="https://chat.test", admin_passphrase=password,
                                   mcp_path="/mcp", state_path=path)


def register(auth):
    data = auth.register_client({"redirect_uris": ["http://127.0.0.1/callback"]})
    cid = data["client_id"]
    tokens = auth._issue_grant_pair(client_id=cid, scope="mcp:tools offline_access",
                                    resource=auth.resource_url, include_refresh=True)
    return cid, tokens


@pytest.mark.parametrize("failure", ["denied", "truncated", "missing", "wrong_type", "id", "expiry"])
def test_recover_without_replacing_registration(tmp_path, monkeypatch, failure):
    state = tmp_path / "test.json"
    auth = provider(state)
    assert not state.exists()
    cid, tokens = register(auth)
    original = state.read_bytes()
    payload = json.loads(original)
    with monkeypatch.context() as patch:
        if failure == "denied":
            patch.setattr(Path, "read_text", Mock(side_effect=PermissionError("sensitive-path")))
        elif failure == "truncated":
            state.write_bytes(original[:-5])
        else:
            if failure == "missing":
                del payload["grants"]
            elif failure == "wrong_type":
                payload["clients"] = []
            elif failure == "id":
                payload["clients"][cid]["client_id"] = "other"
            else:
                next(iter(payload["grants"].values()))["expires_at"] = "invalid"
            state.write_bytes(json.dumps(payload).encode())
        before = state.read_bytes()
        with pytest.raises(ValueError, match="OAuth state") as exc:
            provider(state)
        assert "sensitive-path" not in str(exc.value) and cid not in str(exc.value)
        assert state.read_bytes() == before
    state.write_bytes(original)
    restored = provider(state, "changed")
    assert restored.verify_access_token(tokens["access_token"])
    assert restored._resolve_client(cid).client_id == cid
    assert restored.exchange_token({"grant_type": "refresh_token", "client_id": cid,
                                    "refresh_token": tokens["refresh_token"]})["access_token"]


def oauth_post(auth, route, data):
    app = VideoHttpASGIApp(None, oauth_provider=auth, allowed_hosts=["chat.test"])

    async def post():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://chat.test") as client:
            return await client.post("/oauth/" + route, json=data)
    return asyncio.run(post())


@pytest.mark.parametrize("fail_at", ["write_text", "replace"])
def test_oauth_io_failure_never_publishes_an_unissued_grant(tmp_path, monkeypatch, fail_at):
    state = tmp_path / "test.json"
    auth = provider(state)
    cid, tokens = register(auth)
    before = state.read_bytes()
    refresh = {"grant_type": "refresh_token", "client_id": cid, "refresh_token": tokens["refresh_token"]}
    registration = {"redirect_uris": ["http://127.0.0.1/callback"]}
    with monkeypatch.context() as patch:
        write = Path.write_text

        def interrupted(path, *args, **kwargs):
            if fail_at == "write_text":
                write(path, "partial", encoding="utf8")
            raise PermissionError("private-path")

        patch.setattr(Path, fail_at, interrupted)
        for route, data in [("register", registration), ("token", refresh)]:
            response = oauth_post(auth, route, data)
            assert response.status_code == 503 and response.json()["error"] == "temporarily_unavailable"
            assert "private-path" not in response.text and "access_token" not in response.json()
            assert state.read_bytes() == before
            assert not state.with_suffix(".json.tmp").exists()
    extra = oauth_post(auth, "register", registration)
    assert extra.status_code == 201
    saved = json.loads(state.read_bytes())
    assert set(saved["clients"]) == {cid, extra.json()["client_id"]}
    assert saved["grants"] == json.loads(before)["grants"]
    restarted = provider(state)
    assert restarted.verify_access_token(tokens["access_token"])
    issued = oauth_post(restarted, "token", refresh)
    assert issued.status_code == 200 and issued.json()["refresh_token"] != refresh["refresh_token"]
    denied = oauth_post(provider(state), "token", refresh)
    assert denied.status_code == 400 and denied.json()["error"] == "invalid_grant"


def test_valid_code_survives_io_failure_only_until_success(tmp_path, monkeypatch):
    state = tmp_path / "test.json"
    auth = provider(state)
    redirect = "http://127.0.0.1/callback"
    cid = auth.register_client({"redirect_uris": [redirect]})["client_id"]
    verifier = "v" * 48
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    status, location, _ = auth.handle_authorize_submit({
        "client_id": cid, "redirect_uri": redirect, "response_type": "code", "scope": "mcp:tools offline_access",
        "code_challenge_method": "S256", "code_challenge": challenge, "csrf_nonce": auth._issue_csrf_nonce(),
        "passcode": "test-only",
    })
    assert status == 302
    form = {"grant_type": "authorization_code", "client_id": cid, "redirect_uri": redirect,
            "code_verifier": verifier, "code": parse_qs(urlsplit(location).query)["code"][0]}
    with monkeypatch.context() as patch:
        patch.setattr(Path, "replace", Mock(side_effect=OSError("private-path")))
        assert oauth_post(auth, "token", form).status_code == 503
    assert not json.loads(state.read_bytes())["grants"]
    assert oauth_post(auth, "token", form).status_code == 200
    assert oauth_post(auth, "token", form).status_code == 400
    assert len(json.loads(state.read_bytes())["grants"]) == 2


def test_registration_only_and_full_reset_are_distinct(tmp_path, setup_public):
    svc, delivery, runner, _, _ = setup_public
    state = tmp_path / "test.json"
    auth = provider(state)
    cid, tokens = register(auth)
    tools = server.build_mcp_server(svc, delivery=delivery)
    key = urlsplit(invoke(tools, source=BV)["media_url"]).path.split("/")[2]
    saved = json.loads(state.read_bytes())
    saved["grants"].clear()
    state.write_bytes(json.dumps(saved).encode())
    paused = provider(state)
    assert paused._resolve_client(cid).client_id == cid
    assert not paused.verify_access_token(tokens["access_token"])
    state.unlink()  # Only this synthetic dedicated test instance.
    reset = provider(state)
    with pytest.raises(ValueError, match="Unknown client"):
        reset._resolve_client(cid)
    assert not reset.verify_access_token(tokens["access_token"])
    with pytest.raises(PermissionError):
        reset.exchange_token({"grant_type": "refresh_token", "client_id": cid,
                              "refresh_token": tokens["refresh_token"]})
    with native_delivery.NativeDelivery(svc, "default").open(key) as media:
        assert media is None
    assert len(runner.commands) == 1


@pytest.mark.parametrize("path,method", [("/oauth/register", "register_client"),
    ("/oauth/authorize", "handle_authorize_submit"), ("/oauth/token", "exchange_token"),
    ("/settings", "update_runtime_preferences")])
def test_disconnect_cancels_partial_body(tmp_path, setup_public, monkeypatch, path, method):
    svc, _, _, _, _ = setup_public
    state = tmp_path / "test.json"
    auth = provider(state)
    app = server.build_streamable_http_asgi_app(server.build_mcp_server(svc), svc,
                                                oauth_provider=auth, allowed_hosts=["chat.test"])
    target = svc if path == "/settings" else auth
    action = Mock(wraps=getattr(target, method))
    monkeypatch.setattr(target, method, action)
    sent = []
    complete = b'{"redirect_uris":["http://127.0.0.1/callback"]}'
    async def send(event):
        sent.append(event)

    async def request(url, more):
        queue = iter([{"type": "http.request", "body": complete, "more_body": more},
                      {"type": "http.disconnect"}])
        async def receive():
            return next(queue)
        scope = {"type": "http", "method": "POST", "path": url,
                 "headers": [(b"host", b"chat.test"), (b"content-type", b"application/json")]}
        await asyncio.wait_for(app(scope, receive, send), 1)

    asyncio.run(request(path, True))
    assert not sent and not action.called and not state.exists()
    asyncio.run(request("/oauth/register", False))
    assert sent[0]["status"] == 201 and len(auth._clients) == 1


def test_delivery_logging_is_private_and_nonblocking(setup_public, monkeypatch, capsys):
    from types import SimpleNamespace
    svc, delivery, runner, _, _ = setup_public
    svc.update_runtime_preferences(default_engine="local")
    app = server.build_mcp_server(svc, delivery=delivery)
    assert invoke(app, source=BV, engine="default")["status"] == "media_ready"
    explicit = server.build_mcp_server(svc, delivery=native_delivery.NativeDelivery(svc, "explicit"))
    assert invoke(explicit, source=BV)["status"] == "completed"
    assert invoke(app, source=BV, engine="auto")["status"] == "completed"
    with monkeypatch.context() as patch:
        patch.setattr(delivery, "_issue", Mock(side_effect=RuntimeError("secret-detail")))
        failure = invoke(app, source=BV)
    rows = [json.loads(s.split(" ", 1)[1]) for s in capsys.readouterr().err.splitlines()
            if s.startswith("VIDEO_DELIVERY ")]
    assert [r["engine"] for r in rows if r["stage"] == "report_request"] == ["local", "gemini"]
    assert rows[-1]["stage"] == "failed" and rows[-1]["diagnostic_id"] == failure["diagnostic_id"]
    assert rows[-1]["error_code"] == "MEDIA_DELIVERY_FAILED"
    assert not any(s in str(rows) for s in ("secret-detail", "https://", BV))
    for exc in (ValueError("closed"), BrokenPipeError()):
        patch_stream = SimpleNamespace(write=Mock(side_effect=exc))
        monkeypatch.setattr(native_delivery, "sys", SimpleNamespace(stderr=patch_stream))
        assert invoke(app, source=BV)["status"] == "media_ready"
        with monkeypatch.context() as patch:
            patch.setattr(delivery, "_issue", Mock(side_effect=RuntimeError("secret-detail")))
            assert invoke(app, source=BV)["error_code"] == "MEDIA_DELIVERY_FAILED"
    assert len(runner.commands) == 1

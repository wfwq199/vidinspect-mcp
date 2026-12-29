"""Configuration, HTTP lifetime, privacy and readiness contracts."""
import asyncio
import json
import logging
import os
import socket
import ssl
from types import SimpleNamespace
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest

from video_mcp import chat_check, native_delivery, server
from video_mcp.http_app import _serve_media
from video_mcp.web_login import SingleUserOAuthProvider
from test_chat_routes import BV, invoke
from test_public_bv import setup_public, clips


def test_startup_scopes(tmp_path, monkeypatch):
    # Settings.from_env loads project variables into the current process.
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("VIDEO_MCP_CACHE_DIR", str(tmp_path / "data"))
    (tmp_path / ".env").write_text("VIDEO_MCP_CHATGPT_DELIVERY=default\nVIDEO_MCP_OAUTH_PASSCODE=fixture\n")
    start = Mock()
    monkeypatch.setattr(server, "run_mcp_server", start)
    http = ["--transport", "streamable-http", "--public-base-url", "https://chat.test"]
    for bad in [["--disable-host-check"], ["--allow-anonymous"], ["--auth-token", "test"],
                ["--host", "0.0.0.0"], ["--allow-unrestricted-local-files"], ["--public-base-url", "http://bad"],
                ["--public-base-url", "https://u:p@example.test"], ["--public-base-url", "https://example.test/sub"]]:
        with pytest.raises(SystemExit):
            server.main(http + bad)
    with pytest.raises(SystemExit):
        server.main(http[:2])
    assert not start.called
    assert server.main(http) == 0
    assert start.call_args.kwargs["delivery"].mode == "default"
    assert not start.call_args.args[1].settings.allow_local_files
    monkeypatch.setenv("VIDEO_MCP_CHATGPT_DELIVERY", "explicit")
    server.main(http)
    assert start.call_args.kwargs["delivery"].mode == "explicit"
    monkeypatch.setenv("VIDEO_MCP_CHATGPT_DELIVERY", "bad")
    with pytest.raises(SystemExit):
        server.main(http)
    assert server.main([]) == 0 and start.call_args.kwargs["delivery"] is None
    monkeypatch.setenv("VIDEO_MCP_CHATGPT_DELIVERY", "off")
    server.main(http)
    assert start.call_args.kwargs["delivery"] is None
    monkeypatch.setenv("VIDEO_MCP_CHATGPT_DELIVERY", "default")
    monkeypatch.setenv("VIDEO_MCP_OAUTH_PASSCODE", "")
    with pytest.raises(SystemExit):
        server.main(http)


def test_http_scope_and_ticket_lifetime(setup_public, tmp_path, monkeypatch):
    svc, delivery, runner, _, _ = setup_public
    provider = SingleUserOAuthProvider(public_base_url=delivery.origin, admin_passphrase="unused",
                                       mcp_path="/mcp", state_path=tmp_path / "provider.json")
    token = provider._issue_grant_pair(client_id="fixture", scope="offline_access", resource=provider.resource_url,
                                       include_refresh=False)["access_token"]
    tools = server.build_mcp_server(svc, delivery=delivery)
    app = server.build_streamable_http_asgi_app(tools, svc, oauth_provider=provider, delivery=delivery)
    assert app.uploads is None and app.service is None
    clock = [1]
    monkeypatch.setattr(native_delivery, "time", SimpleNamespace(time=lambda: 1, monotonic=lambda: clock[0]))
    first = invoke(tools, source=BV)["media_url"]
    key = urlsplit(first).path.split("/")[2]
    fixture = runner.clips["av"].read_bytes()

    async def run():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url=delivery.origin) as http:
            assert (await http.get("/mcp", headers={"Authorization": "Bearer " + token})).status_code == 403
            assert (await http.get("/v/" + "a"*43 + "/video.mp4")).status_code == 404
            assert (await http.get(first + "?path=/mcp")).status_code == 404
            assert (await http.get("/upload/abcd")).status_code == 404
            assert (await http.get("/settings")).status_code == 404
            malformed = await http.get("/oauth/authorize?response_type=code&scope=secret-scope")
            assert malformed.status_code == 400 and malformed.json() == {"error": "invalid_request"}
            clock[0] = 300.99
            events = []

            async def send(event):
                events.append(event)
                clock[0] = 301

            await _serve_media(delivery, key, "GET", None, asyncio.Event().wait, send)
            assert b"".join(e.get("body", b"") for e in events) == fixture
            assert (await http.head(first)).status_code == 404
            assert not delivery._tickets
    asyncio.run(run())
    assert invoke(tools, source=BV)["media_url"] != first and len(runner.commands) == 1


def test_disconnect_and_resume_preserve_media(setup_public):
    svc, delivery, runner, _, _ = setup_public
    tools = server.build_mcp_server(svc, delivery=delivery)
    first = invoke(tools, source=BV)["media_url"]
    key = urlsplit(first).path.split("/")[2]
    original = runner.clips["av"].read_bytes()
    recovered = bytearray()

    async def run():
        async def abort(event):
            if event["type"] == "http.response.body":
                recovered.extend(event["body"][:4096])
                raise ConnectionResetError()
        with pytest.raises(ConnectionResetError):
            await _serve_media(delivery, key, "GET", None, asyncio.Event().wait, abort)
        assert len(recovered) == 4096
        async def receive_rest(event):
            recovered.extend(event.get("body", b""))
        await _serve_media(delivery, key, "GET", b"bytes=4096-", asyncio.Event().wait, receive_rest)
    asyncio.run(run())
    assert recovered == original and len(runner.commands) == 1


def test_preflight_protocol(tmp_path):
    origin = "https://chat.test"
    provider = SingleUserOAuthProvider(public_base_url=origin, admin_passphrase="unused",
                                       mcp_path="/mcp", state_path=tmp_path / "state.json")
    fixtures = [(401, {"www-authenticate": provider.www_authenticate_header()}, b""),
                (200, {}, json.dumps(provider.protected_resource_metadata()).encode()),
                (200, {}, json.dumps(provider.authorization_server_metadata()).encode()),
                (404, {"x-vidinspect-media": "1"}, b"")]
    now = [0]

    def exercise(responses, window=120):
        requests = []
        def request(url, method, path, remaining):
            assert url == origin and method in ("HEAD", "GET") and remaining > 0
            requests.append((method, path))
            result = responses.pop(0)
            if isinstance(result, Exception):
                raise result
            return result
        result = chat_check.check_chat(origin, window=window, request=request, clock=lambda: now[0],
                                       sleep=lambda seconds: now.__setitem__(0, now[0] + seconds))
        assert "chat.test" not in str(result)
        return result, requests

    success, requests = exercise([socket.gaierror(), TimeoutError(), ConnectionResetError(),
                                  (530, {}, b""), (502, {}, b""), *fixtures])
    assert success["ready"] and len(requests) == 9 and now[0] == 20
    challenge = provider.www_authenticate_header()
    metadata = challenge.split(" ", 1)[1]
    for header in (f"Basic {metadata}", f'Bearer realm="x", Basic {metadata}',
                   f'Basic realm="Bearer {metadata}"', "Bearer x" + metadata,
                   "Bearer " + metadata.replace("chat.test", "different.test")):
        rejected, attempts = exercise([(401, {"www-authenticate": header}, b"")])
        assert len(attempts) == 1 and rejected["checks"][0]["failure"] == "definition"
    multi = 'Basic realm="a,b", bearer realm="c", ' + metadata
    assert exercise([(401, {"www-authenticate": multi}, b""), *fixtures[1:]])[0]["ready"]
    for failure in [ssl.SSLCertVerificationError(), PermissionError(), (403, {}, b""), (302, {}, b""),
                    (401, {}, b""), (200, {}, b'{"error":{"code":-32600}}')]:
        result, req = exercise([failure])
        assert not result["ready"] and len(req) == 1
    assert result["checks"][0]["rpc_code"] == -32600
    for idx in (1, 2, 3):
        result, req = exercise(fixtures[:idx] + [(fixtures[idx][0], {}, b"{}")])
        assert not result["ready"] and len(req) == idx + 1
    assert len(exercise([TimeoutError()] * 40)[1]) == 30
    assert len(exercise([TimeoutError()] * 4, window=8)[1]) == 2


def test_custom_preflight_path_retry_types_and_partial_timeout(tmp_path):
    from threading import Event
    origin = "https://chat.test"
    provider = SingleUserOAuthProvider(public_base_url=origin, admin_passphrase="synthetic",
                                      mcp_path="/tools/chat", state_path=tmp_path / "test.json")
    challenge = (401, {"www-authenticate": provider.www_authenticate_header()}, b"")
    resource = (200, {}, json.dumps(provider.protected_resource_metadata()).encode())
    auth = provider.authorization_server_metadata()
    steps = [challenge, (503, {}, b""), resource, (200, {}, json.dumps(auth).encode()),
             (404, {"x-vidinspect-media": "1"}, b"")]
    paths = []
    def request(url, method, path, remaining):
        paths.append(path)
        return steps.pop(0)
    assert chat_check.check_chat(origin, mcp_path="tools/chat", request=request, sleep=lambda _: None)["ready"]
    assert paths[0] == "/tools/chat" and paths[1] == paths[2] and len(paths) == 5
    for key, malformed in (("grant_types_supported", "authorization_code refresh_token"),
                           ("code_challenge_methods_supported", "S256"),
                           ("scopes_supported", ["mcp:tools", 0])):
        steps = [challenge, resource, (200, {}, json.dumps({**auth, key: malformed}).encode())]
        result = chat_check.check_chat(origin, mcp_path="/tools/chat", request=request)
        assert not result["ready"] and result["checks"][-1]["failure"] == "definition"
    stop = Event()
    def blocking(url, method, path, remaining):
        if path == "/tools/chat":
            return challenge
        stop.wait(5)
        return resource
    try:
        result = chat_check.bounded_check(origin, .25, mcp_path="/tools/chat", request=blocking)
        assert result["reason"] == "deadline" and result["checks"][0]["http_status"] == 401
        assert result["checks"][1]["stage"] == "resource" and result["checks"][1]["failure"] == "deadline"
    finally:
        stop.set()


def test_private_provider_log_keeps_code_only(tmp_path, capsys):
    from time import monotonic
    from video_mcp.gemini_diagnostics import GeminiDiagnostics
    from video_mcp.gemini_usage import Usage
    profile = SimpleNamespace(name="free", key="synthetic-credential")
    err = RuntimeError(r"provider-sentence C:\Users\fake-owner\foo synthetic-credential")
    diagnostics = GeminiDiagnostics("demo", profile, Usage(tmp_path, private=True))
    record = diagnostics.failure("generate", err, monotonic())
    output = capsys.readouterr().err
    assert record.diagnostic_id in output and "generate" in output
    assert not any(raw in output for raw in ("fake-owner", "provider_message", "provider-sentence", profile.key))


def test_private_event_loop_error_never_formats_request_or_traceback(capsys):
    cfg = server.build_redacted_uvicorn_log_config(private=True)
    assert cfg["loggers"]["asyncio"]["handlers"] == ["private"]
    handler = cfg["handlers"]["private"]["()"]()
    secret = "hidden-fixture"
    try:
        raise ConnectionResetError(secret)
    except ConnectionResetError:
        import sys
        record = logging.LogRecord("asyncio", logging.ERROR, __file__, 0, "/v/%s/video.mp4", (secret,), sys.exc_info())
        handler.emit(record)
    output = capsys.readouterr().err
    assert "transport_error" in output and secret not in output and "Traceback" not in output and __file__ not in output


def test_ready_cli(monkeypatch, capsys):
    from video_mcp import check_cli
    check = Mock(return_value={"ready": False, "checks": [{"http_status": 403}]})
    monkeypatch.setattr(chat_check, "bounded_check", check)
    assert check_cli.main(["--json"]) == 0
    assert "chat" not in json.loads(capsys.readouterr().out)
    assert not check.called
    assert check_cli.main(["--json", "--check-chat", "https://chat.test"]) == 1
    assert not json.loads(capsys.readouterr().out)["chat"]["ready"]


@pytest.mark.parametrize("key,value", [("PUBLIC_BASE_URL", "https://different.test"), ("OAUTH_PASSCODE", "")])
def test_process_shadow(tmp_path, monkeypatch, key, value):
    import setup_chat
    monkeypatch.setattr(os, "environ", {"VIDEO_MCP_" + key: value})
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    prompt = Mock(return_value="unexpected")
    monkeypatch.setattr(setup_chat, "getpass", prompt)
    path = tmp_path / ".env"
    old = b"VIDEO_MCP_PUBLIC_BASE_URL=https://saved.test\nVIDEO_MCP_OAUTH_PASSCODE=synthetic\n"
    path.write_bytes(old)
    with pytest.raises(ValueError, match=key):
        setup_chat.configure(tmp_path, None, "default")
    assert not prompt.called and path.read_bytes() == old


@pytest.mark.parametrize("fmt", [[], ["--json"]])
def test_chat_export(monkeypatch, capsys, fmt):
    from video_mcp import check_cli
    raw = r"C:\Users\fake-owner\synthetic-secret"
    report = dict(os="test", python_version="test", dependencies=[
        dict(name="ffmpeg", available=True, detail=raw, kind="binary", install_hint="")],
        engines_ready={}, profiles=[raw])
    monkeypatch.setattr(check_cli, "collect_environment_report", lambda **kw: report)
    monkeypatch.setattr(chat_check, "bounded_check", lambda *a, **kw: dict(ready=False, checks=[
        dict(stage="mcp", attempt=1, http_status=403, rpc_code=None, failure="unexpected_status", detail=raw)]))
    assert check_cli.main(["--check-chat", "https://chat.test", *fmt]) == 1
    out, err = capsys.readouterr()
    assert "fake-owner" not in out + err and "synthetic-secret" not in out + err
    assert "403" in out and "mcp" in out and "ffmpeg" in out


@pytest.mark.parametrize("fmt", [[], ["--json"]])
@pytest.mark.parametrize("cause", ["encoding", "permission", "dependency"])
def test_chat_configuration_error_is_shareable(tmp_path, monkeypatch, capsys, cause, fmt):
    from video_mcp import check_cli
    marker = "test-user-sensitive"
    monkeypatch.chdir(tmp_path)
    if cause == "encoding":
        (tmp_path / ".env").write_text("VIDEO_MCP_OAUTH_PASSCODE=" + marker, encoding="utf-16")
    elif cause == "permission":
        monkeypatch.setattr(check_cli.Settings, "gemini_keys", Mock(side_effect=PermissionError(marker)))
    else:
        monkeypatch.setattr(check_cli, "collect_environment_report", Mock(side_effect=OSError(marker)))
    check = Mock(side_effect=AssertionError("network should not run"))
    monkeypatch.setattr(chat_check, "bounded_check", check)
    assert check_cli.main(["--check-chat", "https://chat.test", *fmt]) == 1
    out, err = capsys.readouterr()
    assert not err and not check.called
    if cause == "dependency":
        assert "dependencies" in out and "DEPENDENCY_CHECK_FAILED" in out
    else:
        assert "configuration" in out and "CONFIGURATION_UNREADABLE" in out and "UTF-8" in out
    assert not any(s in out for s in (marker, "Traceback", "Users", str(tmp_path), "check_cli.py"))
    if fmt:
        assert not json.loads(out)["chat"]["ready"]


@pytest.mark.skipif(os.name != "nt", reason="Windows environment name matching")
@pytest.mark.parametrize("passkey", ["video_mcp_oauth_passcode"])
def test_setup_case_matches_clean_server(tmp_path, monkeypatch, passkey):
    import subprocess
    import sys
    import setup_chat
    env = {k:v for k,v in os.environ.items() if not k.upper().startswith("VIDEO_MCP_")}
    env["PYTHONPATH"] = os.pathsep.join(str(p) for p in sys.path if p)
    path = tmp_path / ".env"
    original = ("\ufeff# retained\r\nexport video_mcp_public_base_url = https://saved.test\r\n"
                f"{passkey}=unchanged\r\nViDeO_mcp_chatgpt_delivery=off\r\n").encode()
    path.write_bytes(original)
    monkeypatch.setattr(os, "environ", env.copy())
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    monkeypatch.setattr(setup_chat, "getpass", Mock(side_effect=AssertionError("already configured")))
    for _ in range(2):
        setup_chat.configure(tmp_path, None, "default")
        assert path.read_bytes() == original.replace(b"=off", b"=default")
    startup = """
import asyncio
from video_mcp import server
from unittest.mock import Mock
server.run_mcp_server = Mock()
assert server.main(["--transport", "streamable-http", "--disable-local-files"]) == 0
args, kw = server.run_mcp_server.call_args
assert kw['delivery'].mode == 'default'
assert len(asyncio.run(args[0].list_tools())) == 5
assert args[1].settings.oauth_passcode == 'unchanged'
"""
    subprocess.run([sys.executable, "-B", "-c", startup], cwd=tmp_path, env=env, check=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows aliases")
def test_setup_case_conflict_rejected_before_prompt(tmp_path, monkeypatch):
    import setup_chat
    monkeypatch.setattr(setup_chat, "getpass", Mock(side_effect=AssertionError("unexpected input")))
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    path = tmp_path / ".env"
    path.write_text("video_mcp_oauth_passcode=preserved\nVIDEO_MCP_OAUTH_PASSCODE=\n", encoding="utf8")
    old = path.read_bytes()
    with pytest.raises(ValueError, match="VIDEO_MCP_OAUTH_PASSCODE"):
        setup_chat.configure(tmp_path, "https://saved.test", "default")
    assert path.read_bytes() == old


def test_duplicate_credentials_do_not_prompt_or_overwrite(tmp_path, monkeypatch):
    import setup_chat
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(setup_chat, "getpass", Mock(side_effect=AssertionError("unexpected input")))
    path = tmp_path / ".env"
    old = b"VIDEO_MCP_OAUTH_PASSCODE=saved\nVIDEO_MCP_OAUTH_PASSCODE=\n"
    path.write_bytes(old)
    with pytest.raises(ValueError, match="VIDEO_MCP_OAUTH_PASSCODE"):
        setup_chat.configure(tmp_path, "https://saved.test", "default")
    assert path.read_bytes() == old


@pytest.mark.parametrize("fmt", [[], ["--json"]])
def test_preflight_invalid_endpoint_has_no_exception_output(tmp_path, monkeypatch, capsys, fmt):
    from video_mcp import check_cli
    monkeypatch.chdir(tmp_path)
    for args in (["https://sensitive@test.invalid"], ["https://chat.test", "--mcp-path", "/mcp?sensitive"]):
        assert check_cli.main(["--check-chat", *args, *fmt]) == 1
        out, err = capsys.readouterr()
        assert not err and "INVALID_ENDPOINT" in out and "sensitive" not in out
        if fmt:
            assert not json.loads(out)["chat"]["ready"]


@pytest.mark.skipif(os.name != "nt", reason="Case-insensitive environment on Windows")
def test_setup_reuses_parsed_lines_and_keeps_profile_local(tmp_path, monkeypatch):
    import setup_chat
    from video_mcp.config import Settings
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    monkeypatch.setattr(setup_chat, "getpass", Mock(side_effect=AssertionError("unexpected input")))
    path = tmp_path / ".env"
    old = ("\ufeffexport video_mcp_chatgpt_delivery =  off\rVIDEO_MCP_CHATGPT_DELIVERY=off\r"
           "gemini_api_key_free=test-only\rvideo_mcp_oauth_passcode=existing\r"
           "video_mcp_public_base_url=https://saved.test\r").encode()
    path.write_bytes(old)
    setup_chat.configure(tmp_path, None, "default")
    assert path.read_bytes() == old.replace(b"off", b"default")
    settings = Settings.from_env([path])
    assert os.environ["VIDEO_MCP_CHATGPT_DELIVERY"] == "default"
    assert settings.gemini_keys() == {"free": "test-only"} and "GEMINI_API_KEY_FREE" not in os.environ


def test_setup_keeps_saved_state_and_process_separate(tmp_path, monkeypatch):
    import setup_chat
    from video_mcp.config import Settings
    path = tmp_path / ".env"
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    monkeypatch.setattr(setup_chat, "getpass", Mock(side_effect=AssertionError("unexpected prompt")))
    original = b"\xef\xbb\xbf# example\r\nVIDEO_MCP_OAUTH_PASSCODE=stored\r\n"
    path.write_bytes(original)
    setup_chat.configure(tmp_path, "https://saved.test", "explicit")
    assert path.read_bytes().startswith(original) and b"\n" not in path.read_bytes().replace(b"\r\n", b"")
    settings = Settings.from_env([path])
    assert settings.oauth_passcode == "stored" and settings.public_base_url == "https://saved.test"
    path.unlink()
    os.environ.clear()
    os.environ.update(VIDEO_MCP_PUBLIC_BASE_URL="https://temporary.test", VIDEO_MCP_OAUTH_PASSCODE="temp")
    setup_chat.configure(tmp_path, None, "default")
    assert path.read_text().strip() == "VIDEO_MCP_CHATGPT_DELIVERY=default"


def test_setup_competing_write_and_failure(tmp_path, monkeypatch):
    import setup_chat
    path = tmp_path / ".env"
    path.write_bytes(b"# previous\n")
    monkeypatch.setattr(os, "environ", {})
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    winner = b"# concurrent update\nVIDEO_MCP_OAUTH_PASSCODE=other\n"
    def changed(_):
        path.write_bytes(winner)
        return "synthetic"
    monkeypatch.setattr(setup_chat, "getpass", changed)
    with pytest.raises(ValueError, match="changed|更新"):
        setup_chat.configure(tmp_path, "https://saved.test", "default")
    assert path.read_bytes() == winner
    monkeypatch.setattr(os, "fsync", Mock(side_effect=OSError("write failed")))
    with pytest.raises(OSError):
        setup_chat.configure(tmp_path, "https://saved.test", "default")
    assert path.read_bytes() == winner and not list(tmp_path.glob(".env.*"))


@pytest.mark.parametrize("restricted", [False, True])
def test_setup_active_configuration_and_permissions(tmp_path, monkeypatch, restricted):
    import subprocess
    import sys
    import setup_chat
    project = tmp_path / "project"
    project.mkdir()
    path = project / ".env"
    path.write_bytes(b"# stay\nVIDEO_MCP_OAUTH_PASSCODE=synthetic\n")
    if restricted:
        if os.name == "nt":
            from video_mcp.media_storage import secure_staged_file
            secure_staged_file(path)
        else:
            path.chmod(0o600)

    def permissions():
        if os.name != "nt":
            return path.stat().st_mode
        import win32security as security
        flags = security.DACL_SECURITY_INFORMATION
        sd = security.GetFileSecurity(str(path), flags)
        # ReplaceFile can normalize inherited ACE flags. Compare effective rights and inheritance protection.
        acl = sd.GetSecurityDescriptorDacl()
        rights = [(kind, mask, security.ConvertSidToStringSid(sid))
                  for (kind, flags), mask, sid in (acl.GetAce(i) for i in range(acl.GetAceCount()))
                  if not flags & 8]  # INHERIT_ONLY_ACE
        # ReplaceFile can repeat identical inherited grants on Windows runners.
        if all(entry[0] == security.ACCESS_ALLOWED_ACE_TYPE for entry in rights):
            rights = list(dict.fromkeys(rights))
        return bool(sd.GetSecurityDescriptorControl()[0] & security.SE_DACL_PROTECTED), rights
    initial = permissions()
    clean = {k: v for k, v in os.environ.items() if not k.startswith("VIDEO_MCP_")}
    clean["PYTHONPATH"] = os.pathsep.join(str(p) for p in sys.path if p)
    script = "from video_mcp.config import Settings; s=Settings.from_env(); " \
             "assert s.oauth_passcode=='synthetic' and s.public_base_url=='https://saved.test';" \
             "import os; assert os.environ['VIDEO_MCP_CHATGPT_DELIVERY']=='default'"
    monkeypatch.setattr(os, "environ", clean)
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    setup_chat.configure(project, "https://saved.test", "default")
    assert permissions() == initial
    subprocess.run([sys.executable, "-B", "-c", script], cwd=project, env=clean, check=True)


def test_local_setup_reuses_existing_configuration(tmp_path, monkeypatch):
    import setup_chat
    from video_mcp.config import load_dotenv_file
    monkeypatch.setattr(os, "environ", os.environ.copy())
    monkeypatch.setattr(setup_chat.shutil, "which", lambda name: name)
    prompt = Mock(return_value="test-secret")
    monkeypatch.setattr(setup_chat, "getpass", prompt)
    origin = "https://chat.test"
    setup_chat.configure(tmp_path, origin, "default")
    path = tmp_path / ".env"
    before = path.read_bytes()
    setup_chat.configure(tmp_path, None, "default")
    assert prompt.call_count == 1 and before == path.read_bytes()
    assert load_dotenv_file(path, apply=False)["VIDEO_MCP_OAUTH_PASSCODE"] == "test-secret"
    with pytest.raises(ValueError):
        setup_chat.configure(tmp_path, "https://other.test", "default")
    assert before == path.read_bytes()
    monkeypatch.setattr(os, "environ", {})
    path.write_bytes(b"# preserved\r\nVIDEO_MCP_CHATGPT_DELIVERY=off\r\nVIDEO_MCP_OAUTH_PASSCODE=test\r\n")
    setup_chat.configure(tmp_path, origin, "explicit")
    assert b"# preserved\r\nVIDEO_MCP_CHATGPT_DELIVERY=explicit\r\n" in path.read_bytes()
    assert prompt.call_count == 1

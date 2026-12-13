"""Regression tests for Starlette routing and official MCP Streamable HTTP."""
from __future__ import annotations

import base64
import io
import json
from contextlib import asynccontextmanager
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest
from test_batch1_uploads import raw_fixture
from PIL import Image
from test_video_mcp import _make_solid_png, _mock_png_result

pytest.importorskip("starlette")
pytest.importorskip("httpx")
from starlette.applications import Starlette
from starlette.responses import JSONResponse, StreamingResponse
from starlette.routing import Route
from starlette.testclient import TestClient

from video_mcp.config import Settings
from video_mcp.http_app import VideoHttpASGIApp
from video_mcp.server import build_mcp_server, build_streamable_http_asgi_app
from video_mcp.service import VideoMCPService
from video_mcp.web_login import SingleUserOAuthProvider


@pytest.mark.parametrize("canonical,root,path", [
    ("/mcp", "", "/mcp"),
    ("/mcp", "/mcp", "/mcp"),
    ("/mcp", "/gateway", "/gateway/mcp"),
    ("/mcp", "/gateway", "/mcp"),
    ("/mcp", "", "/mcp/"),
    ("/mcp", "/mcp", "/mcp/"),
    ("/custom/mcp", "/proxy", "/proxy/custom/mcp/"),
    ("/custom/mcp/", "", "/custom/mcp"),
    ("/", "", "/"),
])
def test_real_starlette_route(canonical, root, path):
    async def rpc(request):
        return JSONResponse({
            "path": request.scope["path"], "root": request.scope["root_path"],
            "raw": request.scope["raw_path"].decode("ascii"),
            "method": request.method, "payload": await request.json(),
            "accept": request.headers.get("accept"),
            "session": request.headers.get("mcp-session-id"),
            "query": request.query_params.get("test"),
        })
    app = VideoHttpASGIApp(Starlette(routes=[Route(canonical, rpc, methods=["POST", "DELETE"])]),
                           mcp_path=canonical, static_auth_token="test-secret")
    headers = {"Authorization": "Bearer test-secret", "Accept": "application/json, text/event-stream",
               "Mcp-Session-Id": "test-session"}
    with TestClient(app, base_url="http://localhost", root_path=root) as client:
        for method in ("POST", "DELETE"):
            response = client.request(method, path + "?test=1", headers=headers,
                                      json={"id": 1}, follow_redirects=False)
            assert response.status_code == 200
            assert response.json() == {"path": canonical, "root": "", "raw": canonical,
                                       "method": method, "payload": {"id": 1}, "accept": headers["Accept"],
                                       "session": "test-session", "query": "1"}


def test_oauth_bearer_route_and_404_diagnostics(tmp_path, caplog):
    oauth = SingleUserOAuthProvider(public_base_url="https://video.example.com", mcp_path="/mcp",
                                   admin_passphrase="test-passphrase", state_path=tmp_path / "oauth.json")
    # The original test suite exercises the full OAuth PKCE/code/refresh flow.
    # Here mint a grant with the same provider to exercise real ASGI routing.
    grant = oauth._issue_grant_pair(client_id="test-client", scope="mcp:tools",
                                   resource=oauth.resource_url, include_refresh=False)
    token = grant["access_token"]
    calls = []
    @asynccontextmanager
    async def lifespan(_):
        calls.append("started")
        yield
        calls.append("stopped")

    async def rpc(request):
        calls.append("rpc")
        if request.headers.get("mcp-session-id"):
            return JSONResponse({"jsonrpc": "2.0", "id": None,
                                 "error": {"code": -32600, "message": "Session not found"}}, status_code=404)
        return JSONResponse({"ok": True})

    child = Starlette(routes=[Route("/mcp", rpc, methods=["POST"])], lifespan=lifespan)
    app = VideoHttpASGIApp(child, allowed_hosts=["video.example.com"], oauth_provider=oauth)
    headers = {"Authorization": "Bearer " + token}
    with TestClient(app, base_url="https://video.example.com", root_path="/mcp") as client:
        assert client.get("/.well-known/oauth-authorization-server").status_code == 200
        assert client.get("/.well-known/openid-configuration").status_code == 200
        assert client.post("/mcp").status_code == 401
        assert client.post("/mcp", headers={"Authorization": "Bearer wrong"}).status_code == 401
        assert client.post("/mcp", headers={**headers, "Host": "bad.example.com"}).status_code == 421
        assert client.post("/unrelated", headers=headers).status_code == 404
        assert client.post("/mcp/extra", headers=headers).status_code == 404
        assert calls == ["started"]
        assert client.post("/mcp", headers=headers).json() == {"ok": True}
        expired = client.post("/mcp", headers={**headers, "Mcp-Session-Id": "secret-old-session"})
        assert expired.status_code == 404
        assert expired.json()["error"]["message"] == "Session not found"
        assert "response=json, session_header=present" in caplog.text
        assert token not in caplog.text and "secret-old-session" not in caplog.text
    assert calls == ["started", "rpc", "rpc", "stopped"]


def test_sse_forwarding_and_methods():
    async def rpc(request):
        async def stream():
            yield b"event: message\n"
            yield b"data: {}\n\n"
        return StreamingResponse(stream(), media_type="text/event-stream")
    app = VideoHttpASGIApp(Starlette(routes=[Route("/mcp", rpc, methods=["GET"])]),
                           static_auth_token="test-secret")
    with TestClient(app, base_url="http://localhost", root_path="/mcp") as client:
        headers = {"Authorization": "Bearer test-secret", "Accept": "text/event-stream"}
        response = client.get("/mcp/", headers=headers, follow_redirects=False)
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("text/event-stream")
        assert response.content == b"event: message\ndata: {}\n\n"
        assert client.post("/mcp", headers=headers).status_code == 405


def test_sdk_route_mismatch_detected_at_startup():
    def factory(**kwargs):
        return Starlette(routes=[Route("/wrong", lambda request: JSONResponse({}))])
    with pytest.raises(RuntimeError, match="did not register the configured endpoint"):
        build_streamable_http_asgi_app(SimpleNamespace(streamable_http_app=factory),
                                      SimpleNamespace(uploads=None), streamable_http_path="/mcp")


@pytest.mark.parametrize("stateless", [False, True])
def test_installed_sdk_initialize_list_and_call(tmp_path, stateless, monkeypatch):
    monkeypatch.setattr("video_mcp.adaptive.scene_and_motion", lambda *_: ([], {}))
    settings = Settings(gemini_video_model_free="gemini-4-hydrogen",
                        cache_dir=tmp_path / "cache", inline_char_limit=6000,
                        ytdlp_cookies_from_browser="", ffmpeg_bin="ffmpeg", ffprobe_bin="ffprobe",
                        ytdlp_bin="yt-dlp", allow_local_files=False, expose_host_paths=False)
    def media_runner(argv):
        if argv[0] == "ffprobe":
            return CompletedProcess(argv, 0, json.dumps({
                "format": {"duration": "4.0"},
                "streams": [{"codec_type": "video", "width": 80, "height": 46}],
            }), "")
        assert argv[0] == "ffmpeg"
        _make_solid_png(Path(argv[-1]), 80, 46, (73, 110, 142))
        return _mock_png_result(argv)

    service = VideoMCPService(settings=settings, runner=media_runner)
    upload = service.uploads.create_upload()
    raw_fixture(service.uploads, upload, "fixture.mp4", b"fixture")
    mcp = build_mcp_server(service)
    oauth = SingleUserOAuthProvider(public_base_url="https://video.example.com", mcp_path="/mcp",
                                   admin_passphrase="test-passphrase", state_path=tmp_path / "oauth.json")
    token = oauth._issue_grant_pair(client_id="test-client", scope="mcp:tools",
                                   resource=oauth.resource_url, include_refresh=False)["access_token"]
    app = build_streamable_http_asgi_app(mcp, service, stateless_http=stateless,
                                        json_response=True, allowed_hosts=["video.example.com"],
                                        oauth_provider=oauth)
    headers = {"Authorization": "Bearer " + token, "Accept": "application/json, text/event-stream"}
    with TestClient(app, base_url="https://video.example.com", root_path="/mcp") as client:
        def rpc(method, params=None, request_id=None):
            payload = {"jsonrpc": "2.0", "method": method}
            if params is not None:
                payload["params"] = params
            if request_id is not None:
                payload["id"] = request_id
            return client.post("/mcp", headers=headers, json=payload, follow_redirects=False)
        init = rpc("initialize", {"protocolVersion": "2025-03-26", "capabilities": {},
                                  "clientInfo": {"name": "http-test", "version": "1"}}, 1)
        assert init.status_code == 200, init.text
        result = init.json()["result"]
        headers["MCP-Protocol-Version"] = result["protocolVersion"]
        if "Mcp-Session-Id" in init.headers:
            headers["Mcp-Session-Id"] = init.headers["Mcp-Session-Id"]
        assert rpc("notifications/initialized").status_code == 202
        tools = rpc("tools/list", {}, 2)
        assert tools.status_code == 200, tools.text
        tool_map = {t["name"]: t for t in tools.json()["result"]["tools"]}
        assert tool_map.keys() == {
            "inspect_video", "read_timeline_chunk", "zoom_in_frames", "create_video_upload",
            "get_video_upload_status", "check_environment", "probe_video", "get_video_analysis_progress",
        }
        inspect = tool_map["inspect_video"]
        assert inspect["annotations"] == dict(readOnlyHint=False, destructiveHint=False, idempotentHint=False, openWorldHint=True)
        assert tool_map["probe_video"]["annotations"]["readOnlyHint"]
        progress = tool_map["get_video_analysis_progress"]
        assert progress["annotations"] == dict(readOnlyHint=True, destructiveHint=False, idempotentHint=True, openWorldHint=False)
        assert {"analysis_key", "segment_index"} <= inspect["inputSchema"]["properties"].keys()
        assert "include_grid" not in inspect["inputSchema"]["properties"]
        assert set(progress["inputSchema"]["properties"]) == {"analysis_key", "task_id"}
        assert not progress["inputSchema"].get("required")
        for args in ({}, {"task_id": "a" * 32, "analysis_key": "b" * 20}):
            result = rpc("tools/call", {"name": "get_video_analysis_progress", "arguments": args}, 8).json()["result"]
            assert result["isError"] and result["structuredContent"]["error_code"] == "INVALID_ARGUMENT"
        assert inspect["inputSchema"]["properties"]["api_profile"]["anyOf"][0]["enum"] == ["free", "paid"]
        call = rpc("tools/call", {"name": "inspect_video", "arguments": {"source": "unused", "api_profile": "joint"}}, 3)
        assert call.status_code == 200
        result = call.json()["result"]
        assert result["isError"] and json.loads(result["content"][0]["text"])["error_code"] == "INVALID_ARGUMENT"
        call = rpc("tools/call", {"name": "check_environment", "arguments": {}}, 4)
        assert call.status_code == 200, call.text
        result = call.json()["result"]
        assert not result.get("isError", False)
        assert "mcp_sdk_mode" in json.loads(result["content"][0]["text"])
        malformed = "https://example.test/upload/#ticket=synthetic-sensitive-ticket"
        call = rpc("tools/call", {"name": "get_video_upload_status", "arguments": {"upload_id": malformed}}, 7)
        assert call.status_code == 200 and call.json()["result"]["isError"]
        assert "synthetic-sensitive-ticket" not in call.text
        zoom_properties = tool_map["zoom_in_frames"]["inputSchema"]["properties"]
        zoom_help = tool_map["zoom_in_frames"]["description"]
        assert zoom_properties["return_images"]["default"] is True
        assert "content_items" in zoom_help and "native image" in zoom_help
        assert zoom_properties["image_format"]["default"] == "jpeg"
        for as_grid, request_id, format_override in ((True, 5, {}), (False, 6, {"image_format": "png"})):
            expected_type = "jpeg" if as_grid else "png"
            call = rpc("tools/call", {"name": "zoom_in_frames", "arguments": {
                "source": upload["source_ref"], "start_time": "1", "end_time": "2",
                "count": 2, "as_grid": as_grid, "pad_sec": 0, "resolution": "low", **format_override,
            }}, request_id)
            assert call.status_code == 200, call.text
            result = call.json()["result"]
            assert not result.get("isError", False)
            assert "structuredContent" not in result
            metadata, *images = result["content"]
            text = json.loads(metadata["text"])
            assert upload["source_ref"] == text["source"]
            assert len(images) == (1 if as_grid else 2)
            assert len(images) == len(text["images"])
            assert text["frames"][0]["timestamp_sec"] == 1.0
            assert text["frames"][1]["timestamp_sec"] == 2.0
            assert str(tmp_path) not in json.dumps(text)
            for descriptor, block in zip(text["images"], images, strict=True):
                assert descriptor["path"].startswith("cache:")
                assert descriptor["mime_type"] == block["mimeType"] == f"image/{expected_type}"
                with Image.open(io.BytesIO(base64.b64decode(block["data"]))) as image:
                    image.load()
                    assert image.format == expected_type.upper()
                    assert image.size == (descriptor["width"], descriptor["height"])
                    assert image.size == ((640, 180) if as_grid else (80, 46))

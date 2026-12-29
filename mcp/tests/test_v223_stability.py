"""Regression cases for single-flight synchronous calls and sanitized tool errors."""
import asyncio
from contextlib import closing, contextmanager
import json
import os
from pathlib import Path
import socket
import sqlite3
from threading import Event, Thread
from time import monotonic, sleep

import pytest
import uvicorn
from google import genai
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import await_analysis, fixture_download, task_outcome
from test_v222_diagnostics import MODEL, prepare
from video_mcp.cache import operation_lock
from video_mcp.server import build_mcp_server, build_streamable_http_asgi_app
from video_mcp.tool_diagnostics import OperationInProgress
from video_mcp import url_fetcher
from video_mcp.url_fetcher import shared_media_dir


@contextmanager
def listener(service):
    server = build_mcp_server(service)
    app = build_streamable_http_asgi_app(server, service, json_response=True)
    http = uvicorn.Server(uvicorn.Config(app, log_config=None, access_log=False))
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        worker = Thread(target=http.run, kwargs={"sockets": [sock]}, daemon=True)
        worker.start()
        try:
            deadline = monotonic() + 8
            while not http.started and monotonic() < deadline:
                sleep(.02)
            assert http.started
            yield f"http://127.0.0.1:{sock.getsockname()[1]}/mcp"
        finally:
            http.should_exit = True
            worker.join(8)
            assert not worker.is_alive()


def test_long_analysis_returns_before_download_and_survives_disconnect(tmp_path, monkeypatch, public_media_dns):
    # This fixture releases each stage only after a progress snapshot.
    monkeypatch.setattr("video_mcp.server.PROGRESS_WAIT_SECONDS", 0.05)
    from subprocess import CompletedProcess
    from video_mcp.service import VideoMCPService

    hold = float(os.environ.get("VIDEO_MCP_QA_HOLD_SEC", 0))
    service, _, steps = prepare(tmp_path, monkeypatch, {})
    client = genai.Client()
    gates = {phase: (Event(), Event()) for phase in ("redirect_validation", "files_upload", "generate_content")}
    source = "https://www.bilibili.com/video/BV1xx411c7mD"
    models = []

    def wait_at(phase):
        entered, release = gates[phase]
        entered.set()
        assert release.wait(hold + 10)

    def redirect(url):
        wait_at("redirect_validation")
        return url

    original_upload = client.files.upload
    original_generate = client.models.generate_content

    def upload(**kwargs):
        wait_at("files_upload")
        return original_upload(**kwargs)

    def generate(**kwargs):
        wait_at("generate_content")
        models.append(kwargs["model"])
        return original_generate(**kwargs)

    media_calls = []

    def run(argv):
        if "--skip-download" in argv:
            media_calls.append("metadata_fetch")
            return CompletedProcess(argv, 0, '{"duration":1780.7,"title":"fixture"}', "")
        if "-o" in argv:
            media_calls.append("media_download")
            Path(argv[argv.index("-o") + 1]).write_bytes(b"fixture")
            return CompletedProcess(argv, 0, source.rsplit("/", 1)[1] + '\t[{"acodec":"aac"}]\n', "")
        media_calls.append("media_probe")
        return CompletedProcess(argv, 0, json.dumps({
            "format": {"duration": "1780.7"},
            "streams": [{"codec_type": "video", "width": 640, "height": 360, "codec_name": "h264"},
                        {"codec_type": "audio", "codec_name": "aac"}],
        }), "")

    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", redirect)
    client.files.upload = upload
    client.models.generate_content = generate
    service = VideoMCPService(service.settings, runner=run)
    # Allow for scheduling and HTTP startup on shared runners. The worker
    # waits for an explicit release after submission, with a 10 s safety timeout.
    request_timeout = 5

    async def check(url):
        async def invoke(name, args):
            async with streamable_http_client(url) as (read, write):
                async with ClientSession(read, write) as session:
                    await session.initialize()
                    return await session.call_tool(name, args, read_timeout_seconds=request_timeout)

        async def progress(task_id):
            result = await invoke("get_video_analysis_progress", {"task_id": task_id})
            assert not result.is_error
            return json.loads(result.content[0].text)

        began = monotonic()
        accepted = await invoke("inspect_video", {"source": source})
        submit_elapsed = monotonic() - began
        assert not accepted.is_error and submit_elapsed < request_timeout
        assert not media_calls and not gates["redirect_validation"][1].is_set()
        task_id = json.loads(accepted.content[0].text)["task_id"]
        try:
            assert await asyncio.to_thread(gates["redirect_validation"][0].wait, 3)
            snapshot = await progress(task_id)
            assert snapshot["stage"] == "redirect_validation" and not media_calls
            duplicated = await invoke("inspect_video", {"source": source, "api_profile": "free"})
            assert json.loads(duplicated.content[0].text)["task_id"] == task_id

            service.update_runtime_preferences(profile_analysis={"free": {"gemini_video_model": "gemini-4-neon"}})
            service.update_gemini_policy({**service.gemini_admin().policy, "default_api_profile": "paid",
                                          "paid_enabled": True})
            gates["redirect_validation"][1].set()
            assert await asyncio.to_thread(gates["files_upload"][0].wait, 5)
            snapshot = await progress(task_id)
            assert snapshot["status"] == "running" and snapshot["stage"] == "files_upload"
            env = await invoke("check_environment", {})
            assert not env.is_error

            await asyncio.sleep(hold)
            upload_snapshot = await progress(task_id)
            assert upload_snapshot["stage"] == "files_upload"
            assert upload_snapshot["stage_elapsed_sec"] >= hold
            gates["files_upload"][1].set()
            assert await asyncio.to_thread(gates["generate_content"][0].wait, 5)
            assert (await progress(task_id))["stage"] == "generate_content"
        finally:
            for _, release in gates.values():
                release.set()

        outcome = await task_outcome(invoke, task_id)
        assert outcome["status"] == "completed"
        assert outcome["effective_analysis"]["gemini_video_model"] == MODEL
        assert outcome["effective_analysis"]["api_profile"] == "free"
        assert outcome["elapsed_sec"] >= hold
        assert "markdown" not in outcome and outcome["api_token_usage"]["totalTokenCount"] == 62
        cached = await invoke("read_timeline_chunk", {"cache_key": outcome["cache_key"]})
        assert not cached.is_error and json.loads(cached.content[0].text)["summary"] == "synthetic success"

        replay_args = {"source": source, "gemini_video_model": MODEL,
                       "model_override_authorized": True, "api_profile": "free"}
        denied = await invoke("inspect_video", replay_args)
        assert denied.is_error and denied.structured_content["error_code"] == "FREE_OVERRIDE_AUTHORIZATION_REQUIRED"
        _, replay = await await_analysis(invoke, {**replay_args, "free_override_authorized": True})
        assert replay["cache_hit"] and replay["cache_key"] == outcome["cache_key"] and replay["api_requests"] == []
        print(f"OFFLINE LONG ANALYSIS hold={hold:.1f}s acceptance={submit_elapsed:.3f}s "
              f"backend_elapsed={outcome['elapsed_sec']:.3f}s task_id={task_id} cache_key={outcome['cache_key']}")

    with listener(service) as url:
        asyncio.run(check(url))
    assert media_calls == ["metadata_fetch", "media_download", "media_probe"]
    assert steps.count("generate_content") == 1 and models == [MODEL]
    with closing(sqlite3.connect(tmp_path / "gemini_usage.sqlite3")) as db:
        assert db.execute("select status,total_tokens from requests").fetchall() == [("ok", 62)]


def test_redirect_preflight_does_not_repeat_initial_dns_validation(tmp_path, monkeypatch):
    from video_mcp import security

    service, _, _ = prepare(tmp_path, monkeypatch, {})
    resolved = []

    def dns(host, port):
        resolved.append((host, port))
        return [(2, 1, 6, "", ("93.184.216.34", port))]

    monkeypatch.setattr(security, "_default_dns_resolver", dns)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects",
                        lambda url: security.validate_outbound_redirects(url, probe_fn=lambda *_: (200, None)))
    url = "https://example.test/fixture"
    assert service._validate_source(url, check_redirects=True) == ("url", None, url)
    assert resolved == [("example.test", 443)]
    assert service._validate_source(url) == ("url", None, url)
    assert resolved == [("example.test", 443)] * 2


@pytest.mark.parametrize("custom", [False, True])
def test_ytdlp_runner_uses_same_network_policy(tmp_path, monkeypatch, custom):
    from subprocess import CompletedProcess
    from types import SimpleNamespace

    proxy_url = "http://127.0.0.1:9009"
    checked, commands = [], []

    @contextmanager
    def proxy():
        yield SimpleNamespace(proxy_url=proxy_url, blocked_targets=[])

    def validate(url, *, resolve_dns=True):
        checked.append(resolve_dns)
        return url

    def run(argv, **_kwargs):
        commands.append(argv)
        if "--skip-download" not in argv:
            Path(argv[argv.index("-o") + 1]).write_bytes(b"mock video")
        return CompletedProcess(argv, 0, "{}", "")

    monkeypatch.setattr(url_fetcher, "OutboundSSRFProxy", proxy)
    monkeypatch.setattr(url_fetcher, "validate_outbound_url", validate)
    monkeypatch.setattr("video_mcp.media.run_media_command", run)
    kwargs = {"runner": run} if custom else {}
    url = "https://example.test/video"
    url_fetcher.fetch_url_metadata_and_subtitles(url, None, **kwargs)
    fixture_download(url, tmp_path, **kwargs)

    assert checked == [True, True] and len(commands) == 2
    assert all(command[command.index("--proxy") + 1] == proxy_url for command in commands)


def test_failed_download_never_publishes_partial_and_signed_urls_are_isolated(tmp_path, public_media_dns):
    from subprocess import CompletedProcess
    url = "https://example.com/video.mp4"
    directory = shared_media_dir(tmp_path, url)
    def bad(argv):
        Path(argv[argv.index("-o")+1]).write_bytes(b"partial")
        return CompletedProcess(argv, 1, "", "failed")
    with pytest.raises(RuntimeError):
        fixture_download(url, directory, runner=bad)
    assert not (directory/"video_low.mp4").exists()
    with operation_lock(directory):
        with pytest.raises(OperationInProgress):
            fixture_download(url, directory, runner=bad)
    assert shared_media_dir(tmp_path, url+"?token=a") != shared_media_dir(tmp_path, url+"?token=b")


@pytest.mark.parametrize("name", ["inspect_video", "zoom_in_frames"])
def test_sdk_sanitized_source_failure(tmp_path, monkeypatch, name):
    service, _, _ = prepare(tmp_path, monkeypatch, {})
    def fail(*args, **kwargs):
        raise PermissionError("Cookie=private; C:/host/secret upload-ticket OAuth secret ?xsec_token=private")
    monkeypatch.setattr(service, "_validate_source", fail)
    args = {"source":"https://example.org/?xsec_token=private","start_time":"1","end_time":"2"}
    protocol = build_mcp_server(service)
    if name == "inspect_video":
        rejected, outcome = asyncio.run(await_analysis(protocol.call_tool, args))
        assert not rejected and outcome["status"] == "failed"
        data = outcome["error"]
    else:
        result = asyncio.run(protocol.call_tool(name, args))
        assert result.is_error
        data = json.loads(result.content[0].text)
        assert result.structured_content == data
    assert data["stage"] == "tool_execution" and data["error_code"] == "ACCESS_DENIED"
    assert set(data) == {"stage","error_code","diagnostic_id","retryable","message","suggested_action"}
    assert not any(s in str(data) for s in ("Cookie", "C:/", "upload-ticket", "OAuth", "xsec_token", "private"))

def test_sdk_argument_error_is_structured_and_strips_rejected_input(tmp_path, monkeypatch):
    service, _, _ = prepare(tmp_path, monkeypatch, {})
    async def check(url):
        async with streamable_http_client(url) as (read, write):
            async with ClientSession(read, write) as session:
                await session.initialize()
                result = await session.call_tool("zoom_in_frames", {
                    "source": "https://example.org/?token=private-value", "start_time": "0",
                    "end_time": "1", "count": "C:/secret/private-value"})
                assert result.is_error
                data = json.loads(result.content[0].text)
                assert result.structured_content == data and data["stage"] == "input_validation"
                assert "private-value" not in result.model_dump_json()
    with listener(service) as url:
        asyncio.run(check(url))

def test_completed_alternate_container_keeps_its_extension(tmp_path, public_media_dns):
    from subprocess import CompletedProcess
    calls = []
    def download(argv):
        calls.append(argv)
        Path(argv[argv.index("-o")+1]).with_suffix(".webm").write_bytes(b"video")
        return CompletedProcess(argv, 0, "", "")
    for _ in range(2):
        media = fixture_download("https://example.org/clip", tmp_path, runner=download)
        assert media.name == "video_low.webm" and media.read_bytes() == b"video"
    assert len(calls) == 1


def test_zoom_grid_request_with_one_decodable_frame_returns_standalone(tmp_path, monkeypatch):
    from PIL import Image

    service, video, _ = prepare(tmp_path, monkeypatch, {})
    def extract(_video, times, work, **options):
        assert len(times) == 3
        path = work / "single.png"
        Image.new("RGB", (1920, 1080), "red").save(path)
        return [{"path": str(path), "timestamp_sec": 0.5, "timestamp": "00:00.500",
                 "mime_type": "image/png", "width": 1920, "height": 1080}]

    monkeypatch.setattr("video_mcp.adaptive.scene_and_motion", lambda *_: ([], {}))
    monkeypatch.setattr("video_mcp.service.extract_frames", extract)
    result = service.zoom_in_frames(str(video), 0, 1, count=3, pad_sec=0,
                                    as_grid=True, resolution="medium", encode_base64=True)
    assert result["grid_image"] is None and result["frame_count"] == 1
    descriptor, = result["images"]
    assert (descriptor["width"], descriptor["height"], descriptor["mime_type"]) == (1280, 720, "image/jpeg")
    assert descriptor["timestamp_sec"] == 0.5

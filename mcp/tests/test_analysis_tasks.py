"""Offline acceptance for task restarts, failures and read-only status queries."""

import asyncio
from contextlib import asynccontextmanager
import json
import os
from pathlib import Path
from subprocess import CompletedProcess
import sys
from time import monotonic

import pytest
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from conftest import await_analysis
from test_v222_diagnostics import prepare
from video_mcp.server import build_mcp_server
from video_mcp.service import VideoMCPService


def test_killed_stdio_worker_does_not_restart_running_or_queued_tasks(tmp_path):
    bootstrap = """
import os
from pathlib import Path
from threading import Event
from video_mcp import server
server.PROGRESS_WAIT_SECONDS = 0.05  # Worker is intentionally held until the test kills it.
from video_mcp.engines import LocalFallbackEngine

def pause(self, source, **kwargs):
    Path(source + ".entered").write_text("1")
    Event().wait()

LocalFallbackEngine.analyze = pause
Path("mcp-worker.pid").write_text(str(os.getpid()))
raise SystemExit(server.main(["--transport", "stdio"]))
"""
    params = StdioServerParameters(command=sys.executable, args=["-B", "-c", bootstrap], cwd=str(tmp_path),
                                   env={"PYTHONPATH": os.pathsep.join((str(Path(__file__).resolve().parents[1]),
                                                                       os.environ.get("PYTHONPATH", ""))),
                                        "VIDEO_MCP_CACHE_DIR": str(tmp_path / "cache")})
    sources = ["first.mp4", "second.mp4", "queued.mp4"]
    for name in sources:
        (tmp_path / name).write_bytes(name.encode())

    @asynccontextmanager
    async def session():
        async with stdio_client(params) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                yield client

    async def progress(client, task_id):
        reply = await client.call_tool("get_video_analysis_progress", {"task_id": task_id})
        assert not reply.is_error
        return json.loads(reply.content[0].text)

    async def exercise():
        async with session() as client:
            ids = []
            for source in sources:
                reply = await client.call_tool("inspect_video", {"source": source, "engine": "local"})
                assert not reply.is_error
                ids.append(json.loads(reply.content[0].text)["task_id"])
            deadline = monotonic() + 3
            while not all((tmp_path / (src + ".entered")).exists() for src in sources[:2]):
                assert monotonic() < deadline
                await asyncio.sleep(.02)
            assert [(await progress(client, task_id))["status"] for task_id in ids] == ["running", "running", "queued"]
            pid = int((tmp_path / "mcp-worker.pid").read_text())
            os.kill(pid, 15)

        async with session() as restarted:
            assert int((tmp_path / "mcp-worker.pid").read_text()) != pid
            for task_id in ids:
                for _ in range(2):
                    outcome = await progress(restarted, task_id)
                    assert outcome["status"] == "interrupted" and "cache_key" not in outcome
            assert not (tmp_path / (sources[-1] + ".entered")).exists()
            assert not (tmp_path / "cache" / "gemini_usage.sqlite3").exists()

    asyncio.run(asyncio.wait_for(exercise(), timeout=15))


def test_async_download_failure_preserves_diagnostic_id_and_downloader_evidence(
    tmp_path, monkeypatch, public_media_dns, capsys,
):
    template, _, steps = prepare(tmp_path, monkeypatch, {})
    monkeypatch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", 0)  # Exercise persisted async failure.
    source = "https://example.test/video?token=synthetic-private"
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", lambda url: url)
    downloads = []

    def run(argv):
        if "--skip-download" in argv:
            return CompletedProcess(argv, 0, "{}", "")
        downloads.append(argv)
        return CompletedProcess(argv, 9, "", f"ERROR: HTTP Error 403: Forbidden for {source}")

    service = VideoMCPService(template.settings, runner=run)
    server = build_mcp_server(service)
    rejected, outcome = asyncio.run(await_analysis(server.call_tool, {"source": source}))
    assert not rejected and outcome["status"] == "failed"
    error = outcome["error"]
    assert error["stage"] == "media_download" and error["error_code"] == "MEDIA_HTTP_403"
    assert error["retryable"] is False and "cache_key" not in outcome
    records = capsys.readouterr().err.splitlines()
    event, = [json.loads(line.split(" ", 1)[1]) for line in records if line.startswith("VIDEO_MEDIA_DIAGNOSTIC ")]
    assert event["diagnostic_id"] == error["diagnostic_id"]
    assert event["ytdlp_exit_code"] == 9 and event["reported_http_statuses"] == [403]
    assert event["source_host"] == "example.test" and "403: Forbidden" in event["ytdlp_stderr"]
    assert "synthetic-private" not in str(event) + str(outcome)
    assert len(downloads) == 1 and not steps
    restored = build_mcp_server(VideoMCPService(template.settings))
    reply = asyncio.run(restored.call_tool("get_video_analysis_progress", {"task_id": outcome["task_id"]}))
    assert not reply.is_error and json.loads(reply.content[0].text) == outcome


def test_accepted_paid_task_respects_profile_revocation_before_generation(tmp_path, monkeypatch):
    from threading import Event
    from conftest import task_outcome
    from test_v222_diagnostics import MODEL
    from video_mcp.tool_diagnostics import stage

    service, media, steps = prepare(tmp_path, monkeypatch, {}, paid=True)
    server = build_mcp_server(service)
    entered, release = Event(), Event()
    original = service._validate_source

    @stage("source_validation")
    def pause_validation(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "_validate_source", pause_validation)

    async def exercise():
        args = {"source": str(media), "api_profile": "paid", "gemini_video_model": MODEL}
        for flags, code in [
            ({"paid_authorized": True}, "MODEL_OVERRIDE_AUTHORIZATION_REQUIRED"),
            ({"model_override_authorized": True}, "PAID_AUTHORIZATION_REQUIRED"),
        ]:
            reply = await server.call_tool("inspect_video", {**args, **flags})
            assert reply.is_error and reply.structured_content["error_code"] == code
        assert not service.analysis_tasks.root.exists()
        reply = await server.call_tool("inspect_video", {**args, "paid_authorized": True,
                                                         "model_override_authorized": True})
        assert not reply.is_error
        task_id = json.loads(reply.content[0].text)["task_id"]
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            service.update_gemini_policy({**service.gemini_admin().policy, "free_enabled": True,
                                          "paid_enabled": False})
        finally:
            release.set()
        outcome = await task_outcome(server.call_tool, task_id)
        assert outcome["status"] == "failed" and outcome["error"]["error_code"] == "GEMINI_PROFILE_ERROR"
        assert outcome["error"]["stage"] == "model_selection"

    asyncio.run(exercise())
    assert not steps and not (tmp_path / "gemini_usage.sqlite3").exists()


@pytest.mark.parametrize("fixed_window", [False, True], ids=["whole-video", "fixed-window"])
def test_conflicting_refresh_does_not_reuse_an_active_cache_read(tmp_path, monkeypatch, fixed_window):
    monkeypatch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", 0)  # Assert all asynchronous receipts.
    from contextlib import closing
    import sqlite3
    from threading import Event

    from conftest import task_outcome
    from test_v222_diagnostics import MODEL
    from video_mcp import adaptive
    from video_mcp.models import VideoMetadata

    service, media, steps = prepare(tmp_path, monkeypatch, {}, paid=True)
    server = build_mcp_server(service)
    original = service._validate_source
    entered, release = Event(), Event()
    release.set()

    def validate(*args, **kwargs):
        entered.set()
        assert release.wait(8)
        return original(*args, **kwargs)

    monkeypatch.setattr(service, "_validate_source", validate)
    monkeypatch.setattr(adaptive, "encode_clip", lambda *_: media)
    for module in ("media", "engines"):
        monkeypatch.setattr(f"video_mcp.{module}.probe_video",
                            lambda *_, **__: VideoMetadata(str(media), "local", duration_sec=10))

    async def submit(arguments):
        result = await server.call_tool("inspect_video", arguments)
        return result.is_error, json.loads(result.content[0].text)

    async def exercise():
        args = {"source": str(media), "api_profile": "paid", "paid_authorized": True,
                "gemini_video_model": MODEL, "model_override_authorized": True}
        if fixed_window:
            denied, plan = await await_analysis(server.call_tool, {**args, "adaptive_sampling": True})
            assert not denied and plan["status"] == "completed"
            args = {"analysis_key": plan["analysis_key"], "segment_index": 1}
        denied, original_report = await await_analysis(server.call_tool, args)
        assert not denied and original_report["status"] == "completed"
        assert steps.count("generate_content") == 1
        refresh = {**args, "force_refresh": True, "paid_authorized": True, "model_override_authorized": True}

        async def check_overlap(active, conflicting):
            entered.clear()
            release.clear()
            rejected, accepted = await submit(active)
            assert not rejected
            task_id = accepted["task_id"]
            try:
                assert await asyncio.to_thread(entered.wait, 3)
                rejected, duplicate = await submit(active)
                assert not rejected and duplicate["task_id"] == task_id
                rejected, conflict = await submit(conflicting)
                assert rejected, conflict
                assert conflict["error_code"] == "REQUEST_IN_PROGRESS"
                assert conflict["task_id"] == task_id and conflict["retryable"] is True
                assert "force_refresh" in conflict["suggested_action"]
                assert steps.count("generate_content") == 1
            finally:
                release.set()
                outcome = await task_outcome(server.call_tool, task_id)
            assert outcome["status"] == "completed"
            assert outcome["cache_key"] == original_report["cache_key"]
            return task_id, outcome

        normal_id, normal = await check_overlap(args, refresh)
        assert normal["cache_hit"] is True and normal["api_requests"] == []
        assert steps.count("generate_content") == 1

        refresh_id, refreshed = await check_overlap(refresh, args)
        assert refresh_id != normal_id and refreshed["cache_hit"] is False
        assert len(refreshed["api_requests"]) == 1

    asyncio.run(exercise())
    assert steps.count("generate_content") == 2
    assert len(list(service.analysis_tasks.root.iterdir())) == (4 if fixed_window else 3)
    with closing(sqlite3.connect(tmp_path / "gemini_usage.sqlite3")) as db:
        assert db.execute("SELECT profile, status FROM requests").fetchall() == [("paid", "ok"), ("paid", "ok")]


def test_paged_cached_report_keeps_header_and_full_chapters(tmp_path):
    from video_mcp.config import Settings
    from video_mcp.models import TimelineSegment, VideoAnalysisReport, VideoMetadata
    from video_mcp.timeline import validate

    settings = Settings("gemini-4-hydrogen", tmp_path, 350, "", "ffmpeg", "ffprobe", "yt-dlp",
                        expose_host_paths=False)
    service = VideoMCPService(settings)
    source = str(tmp_path / "private-media" / "fixture.mp4")
    secret = "AIza" + "X" * 30
    warnings = ["One planned range is missing.", f"Credential {secret}: {source}"]
    segments = [TimelineSegment(0, 83.617, visual="Detailed chapter " + "x" * 1500)]
    coverage = {"complete": False, "unanalyzed_ranges": [[83.617, 91.1]]}
    report = VideoAnalysisReport(
        "a" * 20, source, "gemini:gemini-4-hydrogen", None, "saved summary", "",
        VideoMetadata(source, "local", title=f"Original title {secret}", duration_sec=91.1,
                      width=1920, height=1080, fps=29.97, has_audio=True, audio_codec="aac",
                      video_codec="h264", file_size_bytes=12345),
        segments=segments, warnings=warnings, capability_scope="gemini_native",
        analysis_capture={"timeline_validation": validate(segments, 91.1, 0, 91.1), "scope": [0, 91.1],
                          "analysis_coverage": coverage, "analysis_elapsed_sec": 390.406},
    )
    service.cache.save(report)
    before = service.cache.report_json_path(report.cache_key).read_bytes()
    server = build_mcp_server(service)

    async def exercise():
        pages = []
        offset = 0
        while offset is not None:
            reply = await server.call_tool("read_timeline_chunk", {
                "cache_key": report.cache_key, "content_offset": offset, "start_time": "0", "end_time": "5",
            })
            assert not reply.is_error
            page = json.loads(reply.content[0].text)
            assert len(page["content_text"]) <= settings.inline_char_limit
            pages.append(page["content_text"])
            offset = page["next_content_offset"]
        assert len(pages) > 2
        return json.loads("".join(pages))

    chunk = asyncio.run(exercise())
    assert chunk["engine_used"] == report.engine_used and chunk["capability_scope"] == report.capability_scope
    assert chunk["warnings"][0] == warnings[0] and "<credential>" in chunk["warnings"][1]
    assert secret not in str(chunk) and source not in str(chunk)
    assert chunk["source"] == "local:fixture.mp4"
    metadata = report.metadata.to_dict()
    del metadata["source"]
    metadata["title"] = "Original title <credential>"
    assert chunk["metadata"] == metadata
    assert chunk["source_analysis_elapsed_sec"] == 390.406 and chunk["analysis_scope"] == [0, 91.1]
    assert chunk["analysis_coverage"] == coverage
    assert chunk["timeline_validation"] == report.analysis_capture["timeline_validation"]
    assert chunk["segments"] == [segments[0].to_dict()]
    assert service.cache.report_json_path(report.cache_key).read_bytes() == before

@pytest.mark.parametrize("status", ["completed", "failed"])
def test_progress_wait_early_return(tmp_path, status):
    from threading import Event, Timer
    from video_mcp.analysis_tasks import AnalysisTasks
    tasks = AnalysisTasks(tmp_path)
    release = Event()
    def work():
        assert release.wait(3)
        if status == "failed":
            raise RuntimeError("offline failure")
        return {"cache_key": "fixture", "markdown": "text"}
    key = tasks.submit("wait", work, force_refresh=False)["task_id"]
    try:
        start = monotonic()
        assert tasks.wait_progress(key, .1)["status"] in ("running", "queued")
        assert .08 <= monotonic() - start < 2
        Timer(.1, release.set).start()
        start = monotonic()
        receipt = tasks.wait_progress(key, 15)
        assert monotonic() - start < 2
        assert receipt["status"] == status and "markdown" not in receipt
        assert receipt == AnalysisTasks(tmp_path).wait_progress(key, 15)
    finally:
        release.set()

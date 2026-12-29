"""No-network acceptance for staged analysis and recovery across MCP sessions."""
import asyncio
import json
from pathlib import Path
from subprocess import CompletedProcess
from threading import Event

import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import await_analysis, task_outcome
from test_p0_p1 import LITE, fixture
from test_v223_stability import listener
from video_mcp import adaptive
from video_mcp.gemini_diagnostics import Diagnostic, GeminiRequestError
from video_mcp.models import VideoMetadata
from video_mcp.service import VideoMCPService
from video_mcp.server import build_mcp_server


def test_staged_window_survives_disconnect_and_resumes_once(tmp_path, monkeypatch, capsys):
    # This fixture releases each stage only after a progress snapshot.
    monkeypatch.setattr("video_mcp.server.PROGRESS_WAIT_SECONDS", 0.05)
    entered, release = Event(), Event()
    planning, continue_plan = Event(), Event()
    encoded, generated = [], []

    observed = []

    def caller(_key, model, _video, _url, prompt, *, profile, **kwargs):
        observed.append((model, profile.name, kwargs["video_fps"], kwargs["media_resolution"],
                         kwargs["thinking_level"], "keep spoken examples" in prompt))
        window = encoded[-1]
        generated.append((window, profile.name))
        if window == (5, 9):
            entered.set()
            assert release.wait(8)
        if window == (9, 13) and generated.count((window, "free")) == 1:
            raise GeminiRequestError(Diagnostic("b" * 32, "generate_content", LITE, "free", 1,
                                                "ServerError", 503, "UNAVAILABLE", None, None, 1.0, ""))
        end = "00:03" if window == (13, 17) else "00:04"
        return json.dumps({"segments": [{"start_sec": "00:00", "end_sec": end, "visual": "scene"}]})

    template, media, _ = fixture(tmp_path, caller, monkeypatch)

    def encode(_ffmpeg, _source, work, _index, chunk):
        encoded.append((chunk.start, chunk.end))
        path = work / "window.mp4"
        path.write_bytes(b"fixture")
        return path

    def probe(argv):
        if not continue_plan.is_set():
            planning.set()
            assert continue_plan.wait(8)
        duration = "20" if Path(argv[-1]) == media else "4"
        return CompletedProcess(argv, 0, json.dumps({"format": {"duration": duration}, "streams": []}), "")

    monkeypatch.setattr(adaptive, "encode_clip", encode)
    service = VideoMCPService(template.settings, runner=probe, gemini_caller=caller)
    args = dict(source=str(media), api_profile="free", gemini_video_model=LITE, model_override_authorized=True,
                adaptive_sampling=True,
                segment_duration_sec=4, start_time="5", end_time="17", focus="keep spoken examples",
                video_fps=1, media_resolution="medium", thinking_level="medium", detail="high")

    async def exercise(url):
        async def invoke(name, inputs):
            async with streamable_http_client(url) as (read, write):
                async with ClientSession(read, write) as client:
                    await client.initialize()
                    return await client.call_tool(name, inputs)

        async def call(name, inputs):
            reply = await invoke(name, inputs)
            return reply.is_error, json.loads(reply.content[0].text)

        error, submission = await call("inspect_video", args)
        assert not error and submission["status"] in ("queued", "running")
        try:
            assert await asyncio.to_thread(planning.wait, 3)
            error, stage = await call("get_video_analysis_progress", {"task_id": submission["task_id"]})
            assert not error and stage["status"] == "running" and stage["stage"] == "media_probe"
        finally:
            continue_plan.set()
        outcome = await task_outcome(invoke, submission["task_id"])
        assert outcome["status"] == "completed" and not encoded and not generated
        error, prepared = await call("get_video_analysis_progress", {"analysis_key": outcome["analysis_key"]})
        assert not error
        assert outcome["windows"] == prepared["windows"]
        assert prepared["pending_windows"] == 3
        assert prepared["analysis_coverage"]["unanalyzed_ranges"] == [[5, 17]]
        key = prepared["analysis_key"]
        plan = json.loads((tmp_path / key / "segment-plan.json").read_bytes())
        assert plan["requested_analysis"]["focus"] == args["focus"]
        assert plan["source"] == args["source"]
        assert plan["effective_analysis"]["gemini_video_model"] == LITE
        service.update_runtime_preferences(video_fps=9, media_resolution="low", thinking_level="low",
                                           segment_duration_sec=12, adaptive_sampling=False)
        window = {"analysis_key": key, "segment_index": 1}
        error, first = await call("inspect_video", window)
        assert not error and first["status"] in ("queued", "running")
        try:
            assert await asyncio.to_thread(entered.wait, 3)
            busy, pending = await call("inspect_video", window)
            assert not busy and pending["task_id"] == first["task_id"]
            assert pending["status"] == "running"
            assert generated == [((5, 9), "free")]
        finally:
            release.set()

        finished = await task_outcome(invoke, first["task_id"])
        assert finished["status"] == "completed" and finished["window_status"] == "complete"
        error, progress = await call("get_video_analysis_progress", {"analysis_key": key})
        assert not error
        assert progress["completed_windows"] == 1
        assert progress["pending_windows"] == 2
        assert progress["analysis_coverage"]["unanalyzed_ranges"] == [[9, 17]]
        saved_key = progress["windows"][0]["cache_key"]
        # A completed report must win even when an older failure marker remains.
        (tmp_path / saved_key / "window-error.json").write_text('{"error_code":"old_failure"}')
        error, replay = await await_analysis(invoke, window)
        assert not error and replay["cache_hit"] and replay["cache_key"] == saved_key
        assert replay["api_requests"] == [] and len(generated) == 1
        error, _ = await call("inspect_video", {**window, "video_fps": 2})
        assert error and _["error_code"] == "PLAN_PARAMETER_MISMATCH" and len(generated) == 1

        error, failed = await await_analysis(invoke, {**window, "segment_index": 2})
        assert not error and failed["status"] == "failed" and failed["error"]["error_code"] == "UNAVAILABLE"
        error, _ = await await_analysis(invoke, {**window, "segment_index": 3})
        assert not error and _["window_status"] == "partial"
        assert len(generated) == 3
        return key

    with listener(service) as url:
        key = asyncio.run(exercise(url))

    traces = [json.loads(line.removeprefix("VIDEO_TIMING ")) for line in capsys.readouterr().err.splitlines()
              if line.startswith("VIDEO_TIMING ")]
    failure, = [trace for trace in traces if trace["diagnostic_id"] == "b" * 32]
    assert failure["outcome"] == "error" and failure["failed_stage"] == "generate_content"

    restored = VideoMCPService(template.settings, runner=probe, gemini_caller=caller)
    protocol = build_mcp_server(restored)

    def call_tool(name, args):
        if name == "inspect_video":
            rejected, result = asyncio.run(await_analysis(protocol.call_tool, args))
            assert not rejected and result["status"] == "completed"
            return result
        result = asyncio.run(protocol.call_tool(name, args))
        assert not result.is_error
        return json.loads(result.content[0].text)

    progress = call_tool("get_video_analysis_progress", {"analysis_key": key})
    assert [window["status"] for window in progress["windows"]] == ["complete", "failed", "partial"]
    assert progress["completed_windows"] == 2 and progress["failed_windows"] == 1
    assert progress["analysis_coverage"] == {
        "complete": False, "unanalyzed_ranges": [[9, 13], [16, 17]], "covered_fraction": pytest.approx(7 / 12),
    }
    for window, span in zip((progress["windows"][0], progress["windows"][2]), ((5, 9), (13, 16))):
        chunk = call_tool("read_timeline_chunk", {"cache_key": window["cache_key"],
                                                   "start_time": str(window["start_sec"]),
                                                   "end_time": str(window["end_sec"])})
        assert [(s["start_sec"], s["end_sec"]) for s in chunk["segments"]] == [span]
    assert generated == [((5, 9), "free"), ((9, 13), "free"), ((13, 17), "free")]


    # A concurrent successful writer can remove the marker during a progress read.
    marker = tmp_path / (key + "-w2") / "window-error.json"
    read_bytes = Path.read_bytes

    def racing_read(path):
        if path == marker:
            raise FileNotFoundError(path)
        return read_bytes(path)

    with monkeypatch.context() as scoped:
        scoped.setattr(Path, "read_bytes", racing_read)
        progress = call_tool("get_video_analysis_progress", {"analysis_key": key})
        assert len(progress["windows"]) == 3

    retry_args = {"analysis_key": key, "segment_index": 2}
    retried = call_tool("inspect_video", retry_args)
    assert retried["cache_hit"] is False
    assert call_tool("inspect_video", retry_args)["cache_hit"] is True
    assert call_tool("get_video_analysis_progress", {"analysis_key": key})["failed_windows"] == 0
    assert not (tmp_path / (key + "-w2") / "window-error.json").exists()
    assert generated[-1] == ((9, 13), "free") and len(generated) == 4
    assert observed == [(LITE, "free", 1, "medium", "medium", True)] * 4


def test_old_plan_is_rejected_without_rewriting_data(tmp_path, monkeypatch):
    from unittest.mock import Mock

    key = "9b17b7ea450ceedd6418"
    original = b"[[0,120],[120,240],[240,360],[360,480],[480,563.617959]]"
    blocked = Mock(side_effect=AssertionError("no Gemini calls"))
    template, _, _ = fixture(tmp_path, blocked, monkeypatch)
    target = tmp_path / key
    target.mkdir()
    path = target / "segment-plan.json"
    path.write_bytes(original)
    protocol = build_mcp_server(template)
    def invoke(name, arguments):
        result = asyncio.run(protocol.call_tool(name, arguments))
        return result.is_error, json.loads(result.content[0].text)

    error, report = invoke("get_video_analysis_progress", {"analysis_key":key})
    assert error and report["error_code"] == "PLAN_NOT_FOUND"
    error, report = invoke("inspect_video", {"analysis_key":key,"segment_index":1})
    assert error and report["error_code"] == "PLAN_NOT_FOUND"
    assert path.read_bytes() == original
    blocked.assert_not_called()


def test_window_plan_error_codes_and_paid_scope(tmp_path, monkeypatch, capsys):
    from unittest.mock import Mock

    caller = Mock(return_value='{"segments":[{"start_sec":"00:00","end_sec":"00:02","visual":"fixture"}]}')
    service, media, _ = fixture(tmp_path, caller, monkeypatch, free_enabled=False, paid_enabled=True, daily_usd=0, monthly_usd=0)
    def probe(*_a, **_kw):
        return VideoMetadata(str(media), "local", duration_sec=4)

    monkeypatch.setattr("video_mcp.media.probe_video", probe)
    monkeypatch.setattr("video_mcp.engines.probe_video", probe)
    monkeypatch.setattr(adaptive, "encode_clip", lambda *_: media)
    protocol = build_mcp_server(service)

    def inspect(**arguments):
        rejected, result = asyncio.run(await_analysis(protocol.call_tool, arguments))
        return result if rejected or result["status"] == "completed" else result["error"]

    inputs = dict(source=str(media), adaptive_sampling=True, segment_duration_sec=2)
    override = dict(gemini_video_model=LITE, model_override_authorized=True)
    assert inspect(**inputs)["error_code"] == "PAID_AUTHORIZATION_REQUIRED"
    assert inspect(**inputs, api_profile="paid", paid_authorized=True,
                   gemini_video_model=LITE)["error_code"] == "MODEL_OVERRIDE_AUTHORIZATION_REQUIRED"
    assert inspect(**inputs, api_profile="paid", **override)["error_code"] == "PAID_AUTHORIZATION_REQUIRED"
    assert inspect(**inputs, api_profile="paid", paid_authorized=True,
                   gemini_video_model="auto", model_override_authorized=True)["error_code"] == "INVALID_ARGUMENT"
    plan = inspect(**inputs, api_profile="paid", paid_authorized=True, **override)
    key = plan["analysis_key"]
    assert plan["effective_analysis"]["api_profile"] == "paid"
    assert caller.call_count == 0
    assert inspect(analysis_key="f" * 20, segment_index=1)["error_code"] == "PLAN_NOT_FOUND"
    assert inspect(analysis_key=key, segment_index=3)["error_code"] == "SEGMENT_INDEX_INVALID"
    assert inspect(analysis_key=key, segment_index=1, force_refresh=True)["error_code"] == "PAID_AUTHORIZATION_REQUIRED"
    assert inspect(analysis_key=key, segment_index=1, adaptive_sampling=False)["error_code"] == "ANALYSIS_MODE_MISMATCH"
    service.update_runtime_preferences(profile_analysis={"paid": {"gemini_video_model": "gemini-4-neon"}})
    service.update_gemini_policy({**service.gemini_admin().policy, "free_enabled": True})
    assert inspect(analysis_key=key, segment_index=1, api_profile="free")["error_code"] == "PLAN_PARAMETER_MISMATCH"

    for index in (1, 2):
        result = inspect(analysis_key=key, segment_index=index)
        assert result["effective_analysis"]["api_profile"] == "paid"
        assert result["effective_analysis"]["gemini_video_model"] == LITE
    assert [call.kwargs["profile"].name for call in caller.call_args_list] == ["paid", "paid"]
    previous = inspect(analysis_key=key, segment_index=1)
    assert previous["cache_hit"] and caller.call_count == 2
    assert inspect(analysis_key=key, segment_index=1, force_refresh=True, paid_authorized=True)[
        "error_code"] == "MODEL_OVERRIDE_AUTHORIZATION_REQUIRED"
    refreshed = inspect(analysis_key=key, segment_index=1, force_refresh=True, paid_authorized=True,
                        model_override_authorized=True)
    assert refreshed["cache_key"] == previous["cache_key"] and not refreshed["cache_hit"]
    assert refreshed["effective_analysis"]["gemini_video_model"] == LITE
    assert caller.call_count == 3
    other = inspect(analysis_key=key, segment_index=2)
    assert other["cache_hit"] and caller.call_count == 3
    service.update_gemini_policy({**service.gemini_admin().policy, "paid_enabled": False})
    assert inspect(analysis_key=key, segment_index=1)["error_code"] == "PROFILE_POLICY_DENIED"
    assert caller.call_count == 3

    media.write_bytes(b"changed video fixture")
    error = inspect(analysis_key=key, segment_index=1)
    assert error["error_code"] == "PLAN_PARAMETER_MISMATCH"
    assert error["analysis_key"] == key and error["segment_index"] == 1 and error["recomputed_key"] != key
    trace = next(json.loads(line.removeprefix("VIDEO_TIMING ")) for line in capsys.readouterr().err.splitlines()
                 if line.startswith("VIDEO_TIMING ") and error["diagnostic_id"] in line)
    assert all(trace[field] == error[field] for field in ("analysis_key","recomputed_key","segment_index"))
    assert all(secret not in str(trace) for secret in ("free-test-key","paid-test-key"))
    assert caller.call_count == 3


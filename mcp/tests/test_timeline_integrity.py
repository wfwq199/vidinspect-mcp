"""No-network regressions for model time coordinates, evidence preservation and safe lookup."""
import json
import asyncio
from pathlib import Path
from subprocess import CompletedProcess
from unittest.mock import Mock
import pytest
from mcp import ClientSession
from mcp.client.streamable_http import streamable_http_client

from conftest import await_analysis
from test_p0_p1 import fixture, LITE, NEON
from test_v223_stability import listener
from video_mcp import adaptive
from video_mcp.cache import AnalysisCache
from video_mcp.models import TimelineSegment, VideoMetadata
from video_mcp.service import VideoMCPService
from video_mcp.server import build_mcp_server
from video_mcp.timeline import model_seconds, validate


def sdk_calls(service, *calls):
    async def run(url):
        async with streamable_http_client(url) as (read, write):
            async with ClientSession(read, write) as client:
                await client.initialize()
                responses = []
                for tool, args in calls:
                    if tool == "inspect_video":
                        responses.append(await await_analysis(client.call_tool, args))
                    else:
                        reply = await client.call_tool(tool, args)
                        responses.append((reply.is_error, json.loads(reply.content[0].text)))
                return responses

    with listener(service) as endpoint:
        return asyncio.run(run(endpoint))


def test_native_invalid_timeline_returns_full_content_via_sdk(tmp_path, monkeypatch):
    raw = json.dumps({"summary": "summary", "segments": [
        {"start_sec": 5, "end_sec": 11, "visual": "opening scene"},
        {"start_sec": 111, "end_sec": 152, "dialogue": "unabridged dialogue", "bgm_and_audio": "distant score",
         "sync_notes": "beat on the cut", "inference_notes": "possible change of speaker", "tags": ["speaker"]},
    ]})
    service, media, result, caller = mock_analysis(tmp_path, monkeypatch, raw, duration=20)
    inspect = {"source": str(media), "gemini_video_model": LITE, "model_override_authorized": True,
               "start_time": "5", "end_time": "15"}
    read = {"cache_key": result["cache_key"], "start_time": "5", "end_time": "7"}
    submitted, retrieved = sdk_calls(service, ("inspect_video", inspect), ("read_timeline_chunk", read))
    assert not submitted[0] and submitted[1]["status"] == "completed"
    assert submitted[1]["cache_hit"] and submitted[1]["cache_key"] == read["cache_key"]
    is_error, reply = retrieved
    assert not is_error
    assert reply["timeline_validation"]["status"] == "partial"
    assert [row["visual"] for row in reply["segments"]] == ["opening scene"]
    assert reply["analysis_coverage"] == {"complete":False, "unanalyzed_ranges":[[11,15]]}
    chapter, = reply["unverified_chapters"][0]["chapters"]
    assert chapter["time_validation"]["original"] == [111, 152]
    assert [chapter[field] for field in ("dialogue", "bgm_and_audio", "sync_notes", "inference_notes", "tags")] == [
        "unabridged dialogue", "distant score", "beat on the cut", "possible change of speaker", ["speaker"],
    ]
    assert reply["raw_model_output"] == raw
    assert caller.call_count == 1


def test_global_validation_does_not_hide_independent_window_content_via_sdk(tmp_path, monkeypatch):
    from video_mcp.models import VideoAnalysisReport

    service, media, _ = fixture(tmp_path, Mock(side_effect=AssertionError("no generation")), monkeypatch)
    raw = json.dumps({"segments": [{"start_sec": "00:00", "end_sec": "02:04", "dialogue": "full narration"}]})
    rows = [TimelineSegment(120, 240, visual="next window")]
    from video_mcp.adaptive import retain_window_chapters

    good = {"start": 120, "end": 240, "timeline_validation": validate(rows, 240, 120, 240)}
    bad = {"start": 0, "end": 120, "clip_validation": {"duration_sec": 120}}
    assert not retain_window_chapters(bad, raw, 240)
    report = VideoAnalysisReport("a" * 20, str(media), "gemini:offline", "high", "summary", "",
                                VideoMetadata(str(media), "local", duration_sec=240), segments=rows,
                                analysis_capture={"timeline_validation": validate(rows, 240, 0, 240, issues=["ROW_ORDER"]),
                                                  "adaptive_segments": [bad, good]},
                                raw_model_output=json.dumps([{"start_sec": 0, "end_sec": 120, "raw": raw}]))
    service.cache.save(report)
    def read(start, end):
        return "read_timeline_chunk", {"cache_key": report.cache_key, "start_time": start, "end_time": end}
    rejected, adjacent = sdk_calls(service, read("50", "55"), read("120", "240"))
    assert not any(reply[0] for reply in (rejected, adjacent))
    assert rejected[1]["timeline_validation"]["status"] == "invalid"
    assert rejected[1]["segments"] == []
    assert rejected[1]["unverified_chapters"][0]["chapters"][0]["dialogue"] == "full narration"
    assert adjacent[1]["segments"][0]["visual"] == "next window"
    assert not adjacent[1].get("unverified_chapters")


@pytest.mark.parametrize(("bounds","rows","issues"), [
    ((0,20), [(0,20)], set()),
    ((5,15), [(5,10),(10,15)], set()),
    ((0,20), [(0,10),(10.0005,20)], set()),
    ((0,20), [(-2,9),(9,21)], {"OUT_OF_BOUNDS"}),
    ((0,20), [(0,9),(9,9),(9,20)], {"ZERO_LENGTH"}),
    ((0,20), [(0,10),(10,8),(10,20)], {"REVERSED_INTERVAL"}),
    ((0,20), [(10,20),(0,10)], {"ROW_ORDER"}),
    ((0,20), [(0,14),(9,12),(13,20)], set()),
    ((0,20), [(1,9),(11,19)], set()),
    ((0,20), [], {"EMPTY_TIMELINE"}),
    ((30,50), [(0,20)], {"OUT_OF_BOUNDS"}),
])
def test_interval_properties(bounds, rows, issues):
    check = validate([TimelineSegment(*r) for r in rows], 60, *bounds)
    assert set(check["issue_counts"]) == issues
    assert check["status"] == ("invalid" if issues else "valid")


@pytest.mark.parametrize("bad",[None,False,{},float("nan"),"inf","1:78","1:02:60"])
def test_input_times_must_be_finite_and_explicit(bad):
    with pytest.raises(ValueError):
        model_seconds(bad)
    assert model_seconds("-1.25") == -1.25 and model_seconds("1:02.5") == 62.5


def mock_analysis(tmp_path, monkeypatch, text, *, duration):
    caller = Mock(return_value=text)
    template, media, _ = fixture(tmp_path, caller, monkeypatch)
    def run(argv):
        if duration is None:
            raise PermissionError("C:/private/secret-token")
        return CompletedProcess(argv, 0, json.dumps({"format":{"duration":duration},
            "streams":[{"codec_type":"video","codec_name":"h264","width":480,"height":320}]}), "")
    service = VideoMCPService(template.settings, runner=run, gemini_caller=caller)
    result = service.inspect_video(str(media), gemini_video_model=LITE, start_time=5, end_time=15)
    return service, media, result, caller


def test_original_rows_and_raw_text_survive_without_exposing_rejected_values(tmp_path, monkeypatch):
    credential = "AIza" + "c" * 30
    rows = [{"start_sec":-1,"end_sec":3,"visual":"shot"},{"start_sec":8,"end_sec":6,"visual":"cut"},
            {"start_sec":credential,"end_sec":15,"visual":"scene"}]
    raw = json.dumps({"segments":rows,"summary":"Original summary","private":credential})
    service,media,result,caller = mock_analysis(tmp_path,monkeypatch,raw,duration=20)
    key = result["cache_key"]
    check = result["timeline_validation"]
    assert check["duration_source"] == "ffprobe" and check["scope"] == [5,15]
    assert {"INVALID_TIMESTAMP","REVERSED_INTERVAL","OUT_OF_BOUNDS"} <= check["issue_counts"].keys()
    assert check["diagnostic_id"] in result["markdown"] and result["warnings"]
    assert credential not in str(result) and "<credential>" in result["raw_model_output"]
    persisted = service.cache.load(key)
    assert persisted.raw_model_output == raw
    assert not persisted.segments
    rejected = persisted.analysis_capture["unverified_chapters"]
    assert [r["time_validation"]["original"] for r in rejected] == [[-1,3],[8,6],[credential,15]]
    result2 = service.inspect_video(str(media),gemini_video_model=LITE,start_time=5,end_time=15)
    assert result2["cache_hit"] and result2["timeline_validation"] == check
    response = asyncio.run(build_mcp_server(service).call_tool(
        "read_timeline_chunk", {"cache_key": key, "start_time": "5", "end_time": "10"}
    ))
    chunk = json.loads(response.content[0].text)
    assert not response.is_error
    assert chunk["timeline_validation"] == check and chunk["segments"] == []
    assert len(chunk["unverified_chapters"][0]["chapters"]) == 3
    assert credential not in str(chunk)
    assert caller.call_count == 1


def test_probe_failure_cached_content_does_not_regenerate(tmp_path, monkeypatch):
    raw = '{"segments":[{"start_sec":5,"end_sec":15,"visual":"scene"}]}'
    service,media,result,caller = mock_analysis(tmp_path,monkeypatch,raw,duration=None)
    key = result["cache_key"]
    assert result["analysis_scope"] is None
    assert result["timeline_validation"]["status"]=="unverified"
    assert service.cache.load(key).metadata.duration_sec == 0
    assert "secret-token" not in str(result)
    original = service.cache.report_json_path(key).read_bytes()
    assert service.read_timeline_chunk(key,5,10)["timeline_validation"]["status"] == "unverified"
    monkeypatch.setattr("video_mcp.service.probe_video",lambda *a,**kw: VideoMetadata("","local",duration_sec=20))
    restored = service.inspect_video(str(media),gemini_video_model=LITE,start_time=5,end_time=15)
    assert restored["cache_hit"] and restored["timeline_validation"]["status"] == "unverified"
    fresh = AnalysisCache(tmp_path)
    chunk = fresh.read_chunk(key, 5, 10)
    assert chunk["segment_count"] == 0 and chunk["unverified_chapters"] and caller.call_count == 1
    assert fresh.report_json_path(key).read_bytes() == original


def test_adaptive_preserves_raw_child_overrun_and_keeps_valid_window(tmp_path, monkeypatch):
    raw = '{"segments":[{"start_sec":0,"end_sec":4,"visual":"scene"}]}'
    service,media,result,_ = mock_analysis(tmp_path,monkeypatch,raw,duration=20)
    original = service.cache.load(result["cache_key"])
    from copy import deepcopy
    ends = iter((4, 6))
    def part(_source, **kwargs):
        report = deepcopy(original)
        end = next(ends)
        report.segments = [TimelineSegment(0,end)]
        report.raw_model_output = json.dumps({"segments":[{"start_sec":0,"end_sec":end,"visual":"scene"}]})
        report.analysis_capture["timeline_validation"] = validate(report.segments,4,0,None)
        return report
    monkeypatch.setattr(service.gemini_engine,"analyze",part)
    monkeypatch.setattr(adaptive,"encode_clip",lambda *a:media)
    report = adaptive.analyze_adaptively(service.gemini_engine,str(media),tmp_path,
             media=(media, VideoMetadata("","local",duration_sec=20)),
             analysis={"video_fps":2,"segment_duration_sec":4},
             model=LITE,focus="",start_sec=8,end_sec=16,request_receipts=[])
    assert [(s.start_sec,s.end_sec) for s in report.segments]==[(8,12)]
    assert report.analysis_capture["timeline_validation"]["status"]=="valid"
    assert report.analysis_capture["adaptive_segments"][1]["clip_validation"]["status"]=="invalid"
    assert report.analysis_capture["analysis_coverage"]=={"complete":False,"unanalyzed_ranges":[[12,16]]}
    records=json.loads(report.raw_model_output)
    assert [r["start_sec"] for r in records]==[8,12]
    assert json.loads(records[1]["raw"])["segments"]==[{"start_sec":0,"end_sec":6,"visual":"scene"}]

def test_failure_allows_explicit_resubmission_without_waiting(tmp_path, monkeypatch):
    from test_v222_diagnostics import MODEL, fake_error, prepare
    from video_mcp.gemini_diagnostics import GeminiRequestError

    failures = {"generate_content": fake_error(504)}
    service, media, steps = prepare(tmp_path, monkeypatch, failures)
    with pytest.raises(GeminiRequestError):
        service.inspect_video(str(media), gemini_video_model=MODEL)
    assert steps.count("generate_content") == 1
    failures.clear()
    recovered = VideoMCPService(service.settings)
    assert not recovered.inspect_video(str(media), gemini_video_model=MODEL)["cache_hit"]
    assert recovered.inspect_video(str(media), gemini_video_model=MODEL)["cache_hit"]
    assert steps.count("generate_content") == 2


def test_fixed_segments_keep_successes_and_cache_incomplete_coverage(tmp_path, monkeypatch):
    from video_mcp.gemini_diagnostics import Diagnostic, GeminiRequestError

    calls = []
    windows = []
    diagnostic = Diagnostic("c" * 32, "generate_content", LITE, "free", 1,
                            "ServerError", 503, "UNAVAILABLE", None, None, 1.0, "")

    def caller(_key, _model, video, _url, prompt, **kwargs):
        calls.append(video.name)
        if video.name == "video.mp4":
            assert "Use numeric seconds" in prompt
            return '{"segments":[{"start_sec":5,"end_sec":130,"visual":"scene"}]}'
        assert kwargs["start_sec"] is None and kwargs["end_sec"] is None
        assert '"start_sec": "00:00"' in prompt and "relative to the start" in prompt
        if video.name == "segment-01.mp4":
            raise GeminiRequestError(diagnostic)
        end = ("01:59" if windows[-1][1] == 125 else "00:59") if video.name == "segment-00.mp4" else "00:05"
        return json.dumps({"segments": [{"start_sec": "00:00", "end_sec": end, "visual": "scene"}]})

    template, media, _ = fixture(tmp_path, caller, monkeypatch)

    def encode(_ffmpeg, _source, work, index, chunk):
        windows.append((chunk.start, chunk.end, chunk.fps))
        path = work / f"segment-{index:02}.mp4"
        path.write_bytes(b"fixture")
        return path

    def run(argv):
        name = Path(argv[-1]).name
        duration = 140 if name == "video.mp4" else windows[-1][1] - windows[-1][0]
        return CompletedProcess(argv, 0, json.dumps({"format": {"duration": duration}, "streams": []}), "")

    monkeypatch.setattr(adaptive, "encode_clip", encode)
    monkeypatch.setattr(adaptive, "scene_and_motion", Mock(side_effect=AssertionError("fixed windows need no scene scan")))
    service = VideoMCPService(template.settings, runner=run, gemini_caller=caller)
    args = dict(gemini_video_model=LITE, detail="balanced", start_time=5, end_time=130)
    disabled = service.inspect_video(str(media), **args)
    assert disabled["effective_analysis"]["analysis_method"] == "native"
    assert disabled["effective_analysis"]["segment_duration_sec"] is None
    assert any("timestamps may drift" in warning for warning in disabled["warnings"])
    assert calls == ["video.mp4"] and not windows
    prefs_path = service.settings.cache_dir / "runtime_prefs.json"
    defaults = prefs_path.read_bytes()
    result = service.inspect_video(str(media), api_profile="free", adaptive_sampling=True,
                                   segment_duration_sec=60, **args)
    assert result["effective_analysis"]["api_profile"] == "free" and prefs_path.read_bytes() == defaults
    assert windows == [(5, 65, 4), (65, 125, 4), (125, 130, 4)]
    assert calls == ["video.mp4", "segment-00.mp4", "segment-01.mp4", "segment-02.mp4"]
    assert result["effective_analysis"]["segment_duration_sec"] == 60
    assert result["timeline_validation"]["status"] == "valid"
    assert result["adaptive_segments"][1]["error"]["error_code"] == "UNAVAILABLE"
    coverage = {"complete": False, "unanalyzed_ranges": [[64, 125]]}
    assert result["analysis_coverage"] == coverage
    key = result["cache_key"]
    saved = service.cache.load(key)
    assert [(s.start_sec, s.end_sec) for s in saved.segments] == [(5, 64), (125, 130)]
    assert len(json.loads(saved.raw_model_output)) == 2
    assert service.read_timeline_chunk(key, 64, 125)["segments"] == []
    good = service.read_timeline_chunk(key, 126, 127)
    assert good["segment_count"] == 1 and good["analysis_coverage"] == coverage
    replay = service.inspect_video(str(media), adaptive_sampling=True, segment_duration_sec=60, **args)
    assert replay["cache_hit"] and replay["analysis_coverage"] == coverage and len(calls) == 4
    service.update_runtime_preferences(adaptive_sampling=True)
    default = service.inspect_video(str(media), **args)
    assert default["effective_analysis"]["analysis_method"] == "fixed_segments"
    assert default["effective_analysis"]["segment_duration_sec"] == 120
    assert default["cache_key"] != key and windows[3:] == [(5, 125, 4), (125, 130, 4)]
    native = service.inspect_video(str(media), adaptive_sampling=False, **args)
    assert native["cache_key"] == disabled["cache_key"] and native["cache_hit"] and len(calls) == 6


@pytest.mark.parametrize("stopped", [None, "free", "paid"])
def test_free_overview_then_explicit_paid_window(tmp_path, monkeypatch, stopped):
    from video_mcp.gemini_diagnostics import Diagnostic, GeminiRequestError
    from video_mcp.gemini_profiles import ProfileError

    calls = []
    free_defaults = dict(gemini_video_model=LITE, video_fps=3, thinking_level="low", media_resolution="low", detail="low")
    paid_defaults = dict(gemini_video_model=NEON, video_fps=8, thinking_level="high", media_resolution="high", detail="high")
    defaults_by_profile = {"free": free_defaults, "paid": paid_defaults}

    def caller(_key, model, video, _url, prompt, *, profile, request_receipts, profile_policy, **kwargs):
        index = int(video.stem.split("-")[-1])
        calls.append((index, profile.name))
        assert "relative to the start" in prompt
        actual = defaults_by_profile[profile.name]
        assert model == actual["gemini_video_model"]
        for key in ("video_fps", "media_resolution", "thinking_level"):
            assert kwargs[key] == actual[key]
        assert profile_policy["daily_usd"] == 0.1
        if profile.name == stopped and (profile.name == "paid" or index == 1):
            quota = profile.name == "free"
            raise GeminiRequestError(Diagnostic("d" * 32, "generate_content" if quota else "usage_ledger",
                                                model, profile.name, 1, "ServerError" if quota else "ProfileError",
                                                429 if quota else None, "RESOURCE_EXHAUSTED" if quota else None,
                                                None, None, 0.1, ""))
        request_receipts.append({"profile": profile.name, "model": model, "model_version": model + "-test",
                                 "tokens": {"totalTokenCount": 20}, "estimated_cost_usd": 0.01 if profile.name == "paid" else 0,
                                 "diagnostic_id": "e" * 32})
        return '{"segments":[{"start_sec":"00:00","end_sec":"00:04","visual":"scene"}]}'

    template, media, _ = fixture(tmp_path, caller, monkeypatch, paid_enabled=True, daily_usd=0.1, monthly_usd=0,
                                default_profile="paid", allow_paid_fallback=True)

    def encode(_ffmpeg, _source, work, index, _chunk):
        clip = work / f"segment-{index}.mp4"
        clip.write_bytes(b"fixture")
        return clip

    def run(argv):
        duration = 20 if Path(argv[-1]) == media else 4
        return CompletedProcess(argv, 0, json.dumps({"format": {"duration": duration}, "streams": []}), "")

    monkeypatch.setattr(adaptive, "encode_clip", encode)
    service = VideoMCPService(template.settings, runner=run, gemini_caller=caller)
    service.update_runtime_preferences(profile_analysis=defaults_by_profile)
    args = dict(source=str(media), adaptive_sampling=True, segment_duration_sec=4)
    with pytest.raises(ValueError, match="api_profile"):
        service.inspect_video(**args, api_profile="joint")
    assert not calls
    prefs_path = tmp_path / "runtime_prefs.json"
    defaults = prefs_path.read_bytes()
    result = service.inspect_video(**args)
    assert result["effective_analysis"]["api_profile"] == "free"
    successful = [[0, 4]] if stopped == "free" else [[start, start + 4] for start in range(0, 20, 4)]
    assert [r["source_window_sec"] for r in result["api_requests"]] == successful
    missing = [[4, 20]] if stopped == "free" else []
    assert result["analysis_coverage"] == {"complete": not missing, "unanalyzed_ranges": missing}
    assert len(calls) == (2 if stopped == "free" else 5) and all(name == "free" for _, name in calls)
    if stopped == "free":
        assert result["adaptive_segments"][1]["error"]["error_code"] == "RESOURCE_EXHAUSTED"
    cached = service.inspect_video(**args)
    assert cached["cache_hit"] and cached["api_requests"] == []
    assert cached["adaptive_segments"] == result["adaptive_segments"]
    assert sum((w["tokens"] or {}).get("totalTokenCount", 0) for w in cached["adaptive_segments"]) == 20 * len(successful)
    targeted = {**args, "api_profile": "paid", "paid_authorized": True, "start_time": 8, "end_time": 12}
    if stopped == "paid":
        with pytest.raises(GeminiRequestError, match="usage_ledger"):
            service.inspect_video(**targeted)
    else:
        paid = service.inspect_video(**targeted)
        assert [r["source_window_sec"] for r in paid["api_requests"]] == [[8, 12]]
        assert paid["adaptive_segments"][0]["estimated_cost_usd"] == 0.01
        assert paid["adaptive_segments"][0]["diagnostic_id"] == "e" * 32
        assert paid["cache_key"] != result["cache_key"]
    assert calls[-1] == (0, "paid") and prefs_path.read_bytes() == defaults
    service.update_gemini_policy({**service.gemini_admin().policy, "paid_enabled": False})
    with pytest.raises(ProfileError, match="unavailable under the Manager policy"):
        service.inspect_video(**targeted)
    assert sum(name == "paid" for _, name in calls) == 1


def test_media_probe_reads_only_metadata_and_reports_unknown(tmp_path, monkeypatch, public_media_dns):
    template, media, _ = fixture(tmp_path, Mock(side_effect=AssertionError("no generation")), monkeypatch)
    commands = []

    def run(argv):
        commands.append(argv)
        if argv[0] == "ffprobe":
            data = {"format": {"duration": "3.0"}, "streams": [
                {"codec_type": "video", "codec_name": "h264", "width": 320, "height": 240, "avg_frame_rate": "30/1"},
                {"codec_type": "audio", "codec_name": "aac"},
            ]}
        else:
            data = {"duration": 180, "width": 1920, "height": 1080, "fps": 25, "vcodec": "h264"}
        return CompletedProcess(argv, 0, json.dumps(data), "")

    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", lambda url: url)
    service = VideoMCPService(template.settings, runner=run, gemini_caller=template.gemini_engine.gemini_caller)
    local = service.probe_video(str(media))
    assert local == dict(cached_reports=[], cached_report_count=0, next_history_offset=None,
                         source_type="local", basis="ffprobe", duration_sec=3, fps=30, width=320, height=240,
                         has_audio=True, video_codec="h264", audio_codec="aac", file_size_bytes=media.stat().st_size)
    online = service.probe_video("https://example.com/watch")
    assert online["duration_sec"] == 180 and online["fps"] == 25
    assert online["has_audio"] == online["audio_codec"] == online["file_size_bytes"] == "unknown"
    assert "--skip-download" in commands[1] and "--write-auto-sub" not in commands[1]
    assert not (tmp_path / "gemini_usage.sqlite3").exists()


def test_old_report_is_rejected_without_rewriting(tmp_path):
    cache = AnalysisCache(tmp_path)
    path = cache.report_json_path("oldhistory")
    path.parent.mkdir()
    original = b'{"cache_key": "oldhistory"}'
    path.write_bytes(original)
    assert cache.load("oldhistory") is None
    with pytest.raises(KeyError):
        cache.read_chunk("oldhistory", 0, 120)
    assert path.read_bytes() == original


@pytest.mark.parametrize("reported_end", [60, 61])
def test_fractional_window_end_rounds_only_the_boundary(reported_end):
    from video_mcp.adaptive import retain_window_chapters

    window = {"start": 240, "end": 300.42, "clip_validation": {"duration_sec": 60.44}}
    answer = {"segments": [{"start_sec": 0, "end_sec": reported_end, "visual": "complete"}]}
    rows = retain_window_chapters(window, json.dumps(answer), 300.42)
    assert window["status"] == "complete"
    assert rows[0].end_sec == 300.42
    assert rows[0].time_validation["reason"] == "INTEGER_END_ROUNDING"


@pytest.mark.parametrize("start,end,physical,has_rows", [
    (1, 60, 60.42, True), (0, 59, 60.42, True), (0, 60, 60.1, True),
    (0, 62, 60.42, False), (3, 63, 60.42, False), (240, 300, 60.42, False),
])
def test_fractional_window_does_not_hide_gaps_or_offset(start, end, physical, has_rows):
    from video_mcp.adaptive import retain_window_chapters

    window = {"start": 240, "end": 300.42, "clip_validation": {"duration_sec": physical}}
    answer = {"segments": [{"start_sec": start, "end_sec": end, "visual": "piece"}]}
    rows = retain_window_chapters(window, json.dumps(answer), 300.42)
    assert window["status"] == "partial"
    assert bool(rows) == has_rows


@pytest.mark.parametrize("with_valid_row", [True, False])
def test_unverified_window_content_is_readable_and_adds_no_coverage(tmp_path, monkeypatch, with_valid_row):
    from video_mcp.models import VideoAnalysisReport

    template, media, _ = fixture(tmp_path, Mock(side_effect=AssertionError("no generation")), monkeypatch)
    items = [{"start_sec":"10:00","end_sec":"10:10","visual":"remote-clock error"},
             {"start_sec":"unknown","end_sec":"00:20","dialogue":"unparseable narration"}]
    if with_valid_row:
        items.append({"start_sec":"00:00","end_sec":"00:15","visual":"valid chapter"})

    def analyze(*args, **kwargs):
        return VideoAnalysisReport(kwargs["cache_key"], str(media), "gemini:offline", "balanced",
                                   "window summary", "", VideoMetadata(str(media), "local", duration_sec=30),
                                   raw_model_output=json.dumps({"segments":items}),
                                   analysis_capture={"timeline_validation": validate([],30,0,30)})

    monkeypatch.setattr(template.gemini_engine, "analyze", analyze)
    monkeypatch.setattr("video_mcp.media.probe_video",
                        lambda *_, **kw: VideoMetadata(str(media), "local", duration_sec=80))
    monkeypatch.setattr(adaptive, "encode_clip", lambda *_: media)
    args = {"source":str(media), "adaptive_sampling":True, "gemini_video_model":LITE,
            "start_time":30, "end_time":60, "staged_segments":True}
    plan = template.inspect_video(**args)
    key = plan["analysis_key"]
    [(failed, reply)] = sdk_calls(template, ("inspect_video", {"analysis_key": key, "segment_index": 1}))
    assert not failed
    assert reply["window_status"] == "partial"
    [(failed, chunk)] = sdk_calls(template, ("read_timeline_chunk", {
        "cache_key": reply["cache_key"], "start_time": "30", "end_time": "60",
    }))
    assert not failed
    assert [(s["start_sec"], s["end_sec"]) for s in chunk["segments"]] == ([(30,45)] if with_valid_row else [])
    assert chunk["unverified_chapters"][0]["chapters"][1]["dialogue"] == "unparseable narration"
    assert chunk["unverified_chapters"][0]["window"] == [30,60]
    assert [c["time_validation"]["reason"] for c in chunk["unverified_chapters"][0]["chapters"]] == [
        "OUT_OF_BOUNDS", "INVALID_TIMESTAMP"]
    assert "unparseable narration" in template.cache.report_md_path(reply["cache_key"]).read_text(encoding="utf-8")
    progress = template.get_video_analysis_progress(key)
    assert progress["windows"][0]["status"] == "partial"
    assert progress["content_coverage"] == {"available_windows": [[30, 60]], "missing_windows": []}
    assert progress["analysis_coverage"] == {
        "complete":False, "unanalyzed_ranges":[[45 if with_valid_row else 30,60]],
        "covered_fraction":0.5 if with_valid_row else 0.0}



@pytest.mark.parametrize("reverse", [False, True])
def test_integer_end_rounding_does_not_expand_an_interior_chapter(reverse):
    from video_mcp.adaptive import retain_window_chapters

    items = [
        {"start_sec": 0, "end_sec": 83, "visual": "opening"},
        {"start_sec": 83, "end_sec": 83.617, "visual": "closing"},
    ]
    if reverse:
        items.reverse()
    window = {"start": 0, "end": 83.617, "clip_validation": {"duration_sec": 83.617}}
    rows = retain_window_chapters(window, json.dumps({"segments": items}), 83.617)
    assert [(row.start_sec, row.end_sec) for row in rows] == [(0, 83), (83, 83.617)]
    assert window["status"] == "complete"
    assert window["calibrated_chapters"] == 0


def test_fixed_window_marks_malformed_rows_and_keeps_later_chapters():
    from video_mcp.adaptive import retain_window_chapters

    items = [
        {"start_sec": 0, "end_sec": 40, "visual": "opening"},
        None,
        "malformed entry",
        {"start_sec": 40, "end_sec": 83.617, "visual": "closing"},
    ]
    window = {"start": 0, "end": 83.617, "clip_validation": {"duration_sec": 83.617}}
    rows = retain_window_chapters(window, json.dumps({"segments": items}), 83.617)
    assert [(row.start_sec, row.end_sec) for row in rows] == [(0, 40), (40, 83.617)]
    assert window["status"] == "partial"
    assert [(item["time_validation"]["reason"], item["time_validation"]["row_index"])
            for item in window["unverified_chapters"]] == [("INVALID_ROW", 2), ("INVALID_ROW", 3)]

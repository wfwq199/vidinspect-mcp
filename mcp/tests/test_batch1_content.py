import json
from time import monotonic, sleep
from threading import Barrier
import pytest

from test_p0_p1 import fixture
from video_mcp import adaptive
from video_mcp.models import VideoMetadata


def outcome(tasks, ticket):
    deadline = monotonic() + 5
    while monotonic() < deadline:
        result = tasks.progress(ticket["task_id"])
        if result["status"] not in ("queued", "running"):
            return result
        sleep(.01)
    pytest.fail("task did not finish")


def test_t01_t02_t16_window_sequence(tmp_path, monkeypatch):
    empty = ["", "  ", "{}", '{"segments":[]}', '{"segments":[]}', "00:01–00:02",
             "```json\n[]\n```", "```json\nnull\n```", '[{"start_sec":0,"end_sec":2}]',
             '{"segments":[{"start_sec":0,"end_sec":2}]}',
             '{"segments":[{"start_sec":0,"end_sec":2,"visual":"  ","dialogue":"\\n"}]}']
    good = '{"segments":[{"start_sec":0,"end_sec":2,"dialogue":"Hello"}]}'
    answers = iter([*empty, good, "{}", good])
    calls = []

    def caller(*args, request_receipts, **kw):
        calls.append(1)
        request_receipts.append({"diagnostic_id": "a"*32, "tokens": {"totalTokenCount": 23}})
        return next(answers)

    svc, media, _ = fixture(tmp_path, caller, monkeypatch)
    for module in ("media", "engines"):
        monkeypatch.setattr(f"video_mcp.{module}.probe_video",
                            lambda *a, **kw: VideoMetadata(str(media), "local", duration_sec=2))
    monkeypatch.setattr(adaptive, "encode_clip", lambda *_: media)
    key = svc.inspect_video(str(media), staged_segments=True, adaptive_sampling=True)["analysis_key"]
    tasks = svc.analysis_tasks

    def run():
        args = svc.prepare_analysis(analysis_key=key, segment_index=1)
        return outcome(tasks, tasks.submit(*args, force_refresh=False))

    for i in range(len(empty)):
        failed = run()
        assert failed["status"] == "failed" and failed["error"]["diagnostic_id"]
        assert failed["error"]["error_code"] == "EMPTY_MODEL_RESPONSE"
        assert failed["api_token_usage"]["totalTokenCount"] == 23
        assert failed["api_requests"][0]["diagnostic_id"] == "a"*32
        assert len(calls) == i+1 and failed["cache_hit"] is False
        path = svc.cache.report_json_path(failed["cache_key"])
        assert not path.exists()
        progress = svc.get_video_analysis_progress(key)
        assert progress["failed_windows"] == 1 and not progress["completed_windows"]
        assert progress["analysis_coverage"]["covered_fraction"] == 0
        assert not progress["content_coverage"]["available_windows"]

    assert run()["window_status"] == "complete"
    legacy = json.loads(path.read_bytes())
    legacy["raw_model_output"] = json.dumps([{"start_sec": 0, "end_sec": 2, "raw": "```json\n[]\n```"}])
    path.write_bytes(json.dumps(legacy).encode())
    assert svc.get_video_analysis_progress(key)["analysis_coverage"]["covered_fraction"] == 0
    assert svc.cache.load(failed["cache_key"]) is None
    legacy["analysis_capture"]["adaptive_segments"][0]["status"] = "failed"
    legacy["raw_model_output"] = json.dumps([{"start_sec":0,"end_sec":2,"raw":"{}"}])
    path.write_text(json.dumps(legacy))
    assert svc.get_video_analysis_progress(key)["analysis_coverage"]["covered_fraction"] == 0
    with pytest.raises(KeyError):
        svc.read_timeline_chunk(failed["cache_key"])
    assert run()["status"] == "failed"
    assert run()["window_status"] == "complete"
    assert run()["cache_hit"] and len(calls) == len(empty)+3

    for fn in (lambda: {"status":"failed"}, lambda: 1/0, lambda: {"cache_key":object()}):
        saved = outcome(tasks, tasks.submit("bad", fn, force_refresh=False))
        assert saved["status"] == "failed" and saved["error"]["diagnostic_id"]
        assert tasks.progress(saved["task_id"]) == saved
    barrier = Barrier(2, timeout=3)
    tickets = [tasks.submit(i, lambda: (barrier.wait(), {})[1], force_refresh=False) for i in range(2)]
    assert all(outcome(tasks, t)["status"] == "completed" for t in tickets)


def test_t16_native_and_mixed(tmp_path, monkeypatch):
    replies = iter(["{}", "00:01", "Speaker explains the result."])
    svc, media, _ = fixture(tmp_path, lambda *a, **kw: next(replies), monkeypatch)
    for _ in range(2):
        failed = svc.inspect_video(str(media))
        assert failed["status"] == "failed" and not svc.cache.load(failed["cache_key"])
    good = svc.inspect_video(str(media))
    assert good["timeline_validation"]["status"] != "valid" and "Speaker" in good["raw_model_output"]
    assert svc.inspect_video(str(media))["cache_hit"]
    part = dict(start=0, end=4, clip_validation={"duration_sec":4})
    rows = adaptive.retain_window_chapters(part, json.dumps({"segments":[
        {"start_sec":0,"end_sec":2}, {"start_sec":2,"end_sec":4,"visual":"closing"}]}),4)
    assert [r.start_sec for r in rows] == [2] and part["status"] == "partial"


@pytest.mark.parametrize("raw,valid", [
    pytest.param("```json\n[]\n```", False, id="fenced-empty-array"),
    pytest.param("```JSON\r\nnull\r\n```", False, id="fenced-null"),
    pytest.param('[{"start_sec":0,"end_sec":2}]', False, id="time-only-array"),
    pytest.param('{"segments":[{"start_sec":0,"end_sec":2,"dialogue":"123456"}]}', True, id="digits"),
])
def test_review_content_and_reuse(tmp_path, monkeypatch, raw, valid):
    calls = []

    def caller(*args, request_receipts, **kw):
        calls.append(1)
        request_receipts.append({"diagnostic_id": "d"*32, "tokens": {"totalTokenCount": 17}})
        return raw

    svc, media, _ = fixture(tmp_path, caller, monkeypatch)
    monkeypatch.setattr("video_mcp.engines.probe_video",
                        lambda *a, **kw: VideoMetadata(str(media), "local", duration_sec=2))
    first, second = (svc.inspect_video(str(media)) for _ in range(2))
    key = first["cache_key"]
    path = svc.cache.report_json_path(key)
    print("review", repr(raw), first.get("result_status", first.get("status")),
          "report", path.exists(), "second_hit", second["cache_hit"], "calls", len(calls))
    assert key == second["cache_key"] and not first["cache_hit"]
    assert path.exists() == second["cache_hit"] == valid
    window = dict(start=0, end=2, clip_validation={"duration_sec": 2})
    rows = adaptive.retain_window_chapters(window, raw, 2)
    assert window["status"] == ("complete" if valid else "failed")
    assert [row.dialogue for row in rows] == (["123456"] if valid else [])
    if valid:
        assert len(calls) == 1 and svc.read_timeline_chunk(key)["segments"][0]["dialogue"] == "123456"
    else:
        assert len(calls) == 2
        for result in (first, second):
            assert result["status"] == "failed" and result["error"]["error_code"] == "EMPTY_MODEL_RESPONSE"
            assert result["api_token_usage"]["totalTokenCount"] == 17
            receipt = path.with_name("failed-" + result["error"]["diagnostic_id"] + ".json")
            assert json.loads(receipt.read_bytes())["raw_model_output"] == raw


def test_review_reject_saved_empty_success(tmp_path, monkeypatch):
    replies = iter(["Original", "Recovered"])
    svc, media, _ = fixture(tmp_path, lambda *a, **kw: next(replies), monkeypatch)
    key = svc.inspect_video(str(media))["cache_key"]
    path = svc.cache.report_json_path(key)
    saved = json.loads(path.read_bytes())
    for raw in ("```json\n[]\n```", "```json\nnull\n```", '[{"start_sec":0,"end_sec":2}]'):
        saved["raw_model_output"] = raw
        original = json.dumps(saved).encode()
        path.write_bytes(original)
        assert svc.cache.load(key) is None
        with pytest.raises(KeyError):
            svc.read_timeline_chunk(key)
        assert path.read_bytes() == original
    fresh = svc.inspect_video(str(media))
    assert not fresh["cache_hit"] and fresh["raw_model_output"] == "Recovered"
    assert svc.inspect_video(str(media))["cache_hit"]


def test_review_non_object_content_keeps_text_without_verifying_time():
    for raw in ('["narration"]', '[{"summary":"A covered bridge"}]', '[{"dialogue":"123456"}]',
                '```json\n[{"segments":[{"visual":"opening"}]}]\n```'):
        assert adaptive.response_content(raw) == ([], True)
    for raw in ('[null, {}, []]', '["00:01", "00:02"]', '```json\nfalse\n```', "00:01.500–00:02.000"):
        assert adaptive.response_content(raw) == ([], False)

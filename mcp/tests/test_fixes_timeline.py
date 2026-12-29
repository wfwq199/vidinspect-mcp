import json
import subprocess
from unittest.mock import Mock

import pytest

from test_p0_p1 import fixture
from video_mcp.adaptive import retain_window_chapters
from video_mcp.models import VideoMetadata
from video_mcp.timeline import native_chapters


def native(tmp_path, monkeypatch, intervals, duration=762.9):
    raw = json.dumps({"summary": "retained", "segments": [
        dict(start_sec=a, end_sec=b, visual=f"scene {i}") for i, (a,b) in enumerate(intervals)]})
    model = Mock(return_value=raw)
    service, media, _ = fixture(tmp_path, model, monkeypatch)
    monkeypatch.setattr("video_mcp.engines.probe_video",
                        lambda *a, **k: VideoMetadata(str(media), "local", duration_sec=duration))
    result = service.inspect_video(str(media))
    key = result["cache_key"]
    stored = service.cache.report_json_path(key).read_bytes()
    assert json.loads(stored)["raw_model_output"] == raw
    replay = service.inspect_video(str(media))
    assert replay["cache_hit"] and replay["timeline_validation"] == result["timeline_validation"]
    chunk = service.read_timeline_chunk(key)
    assert result["analysis_coverage"] == chunk["analysis_coverage"]
    assert result["analysis_status"]["content_available"] and result["analysis_status"]["content_completed"]
    assert service.cache.report_json_path(key).read_bytes() == stored and model.call_count == 1
    print(intervals, chunk["timeline_validation"]["status"], chunk["analysis_coverage"],
          [(r["start_sec"],r["end_sec"]) for r in chunk["segments"]])
    return service, result, chunk


def test_round_whole_end_and_read_without_rewriting(tmp_path, monkeypatch):
    service, result, chunk = native(tmp_path, monkeypatch, [(0,700),(700,763.0)])
    assert chunk["timeline_validation"]["status"] == "valid"
    assert chunk["analysis_coverage"] == {"complete":True,"unanalyzed_ranges":[]}
    assert chunk["analysis_status"]["timeline_verified"]
    row = chunk["segments"][-1]
    assert row["end_sec"] == 762.9 and row["time_validation"]["original"] == [700,763.0]
    assert row["time_validation"]["reason"] == "INTEGER_END_ROUNDING"
    assert "762.9" in result["markdown"] and "calibrated" in result["markdown"]
    key = result["cache_key"]
    check = chunk["timeline_validation"]
    path = service.cache.report_json_path(key)
    before = path.read_bytes()
    for _ in range(2):
        view = service.read_timeline_chunk(key, 720, 762.9)
        assert view["timeline_validation"]["diagnostic_id"] == check["diagnostic_id"]
        assert view["timeline_validation"]["status"] == "valid"
        assert view["segments"][0]["end_sec"] == 762.9
    assert path.read_bytes() == before


@pytest.mark.parametrize("end", [780,912.5,763.1,"bad"])
def test_bad_tail_isolated(tmp_path, monkeypatch, end):
    svc, result, chunk = native(tmp_path, monkeypatch, [(0,300),(300,700),(700,end)])
    assert chunk["timeline_validation"]["status"] == "partial"
    assert [s["visual"] for s in chunk["segments"]] == ["scene 0","scene 1"]
    assert chunk["analysis_coverage"] == {"complete":False,"unanalyzed_ranges":[[700,762.9]]}
    assert not chunk["analysis_status"]["timeline_verified"]
    bad, = chunk["unverified_chapters"][0]["chapters"]
    assert bad["visual"] == "scene 2" and bad["time_validation"]["original"] == [700,end]
    assert svc.read_timeline_chunk(result["cache_key"],710,730)["segments"] == []
    assert svc.read_timeline_chunk(result["cache_key"],450,500)["segments"][0]["visual"] == "scene 1"


def test_bad_middle_does_not_poison_end_or_certify_itself(tmp_path, monkeypatch):
    _, _, chunk = native(tmp_path, monkeypatch, [(0,300),(400,763),(300,763)])
    assert [s["visual"] for s in chunk["segments"]] == ["scene 0","scene 2"]
    assert chunk["analysis_coverage"] == {"complete":True,"unanalyzed_ranges":[]}
    assert chunk["timeline_validation"]["status"] == "partial"
    assert not chunk["analysis_status"]["timeline_verified"]


@pytest.mark.parametrize("a,b,d", [(0,780,762.9),(0,912.5,762.9),(0,763,762.1),(762.95,763,762.9)])
def test_no_global_grace(tmp_path, monkeypatch, a,b,d):
    _, _, chunk = native(tmp_path, monkeypatch, [(a,b)], d)
    assert chunk["segments"] == [] and chunk["timeline_validation"]["status"] == "invalid"
    assert not chunk["analysis_coverage"]["complete"]


@pytest.mark.parametrize("physical,boundary,reported,fps", [
    (119.966633,120,"01:59.967",29.97), (119.96,120,120,25), (119.96,120,119.96,25), (.68,.72,"00:01",25),
    (2.88,2.9,"00:03",30), (2.88,2.9,"00:02.880",30)])
def test_encoded_and_integer_end_together(physical,boundary,reported,fps):
    window = dict(start=240,end=240+boundary,clip_fps=fps,clip_validation={"duration_sec":physical})
    raw = json.dumps({"segments":[dict(start_sec="00:00",end_sec=reported,visual="tail")]})
    rows = retain_window_chapters(window,raw,window["end"])
    print("physical",physical,boundary,reported,window["status"],[r.time_validation for r in rows])
    row, = rows
    assert row.end_sec == window["end"] and window["status"] == "complete"
    assert row.time_validation["original"] == ["00:00",reported]
    assert row.time_validation["physical_duration_sec"] == physical
    assert row.time_validation["status"] == "calibrated"


def test_covered_fixed_window_still_reports_rejected_chapter(tmp_path, monkeypatch):
    raw = json.dumps({"segments":[dict(start_sec=0,end_sec=4,visual="good"),
                                  dict(start_sec=4,end_sec=780,visual="bad")]})
    svc, media, _ = fixture(tmp_path, Mock(return_value=raw), monkeypatch)
    for module in ("media","engines"):
        monkeypatch.setattr(f"video_mcp.{module}.probe_video",
                            lambda *a, **k: VideoMetadata(str(media), "local", duration_sec=4))
    monkeypatch.setattr("video_mcp.adaptive.encode_clip", lambda *_: media)
    plan = svc.inspect_video(str(media), adaptive_sampling=True, staged_segments=True, segment_duration_sec=4)
    result = svc.inspect_video(analysis_key=plan["analysis_key"], segment_index=1)
    state = result["analysis_status"]
    assert state["content_completed"] and not state["timeline_verified"] and state["partial"]
    assert result["analysis_coverage"] == {"complete":True,"unanalyzed_ranges":[]}
    progress = svc.get_video_analysis_progress(plan["analysis_key"])
    assert progress["analysis_coverage"]["complete"] and progress["windows"][0]["unverified_chapter_count"] == 1


def test_short_final_window_real_encoder(tmp_path):
    from video_mcp.adaptive import Segment, encode_clip
    from video_mcp.media import probe_video
    src = tmp_path/"tail.mp4"
    subprocess.run(["ffmpeg","-v","error","-nostdin","-f","lavfi","-i",
                    "color=blue:s=64x48:r=25:d=2","-vf",r"select=not(eq(n\,42))",
                    "-fps_mode","vfr","-c:v","libx264","-preset","ultrafast",str(src)], check=True)
    clip = encode_clip("ffmpeg",src,tmp_path,0,Segment(1,1.72,2))
    meta = probe_video(clip)
    print("short FFmpeg",meta.duration_sec,meta.fps)
    assert meta.duration_sec == .68 and meta.fps == 25
    window = dict(start=1,end=1.72,clip_fps=meta.fps,clip_validation={"duration_sec":meta.duration_sec})
    raw = '{"segments":[{"start_sec":"00:00","end_sec":"00:01","visual":"blue"}]}'
    row, = retain_window_chapters(window,raw,2)
    print(row.time_validation)
    assert row.end_sec == 1.72 and row.time_validation["reason"] == "ENCODED_END+INTEGER_END_ROUNDING"
    assert window["status"] == "complete"


def test_no_extension_from_unexplained_drift_or_empty_overlap():
    from video_mcp.timeline import window_chapters
    for a,b,d in [(0,3,2.75),(0,3,2.99),(2.89,3,2.88)]:
        rows, rejected = window_chapters([dict(start_sec=a,end_sec=b,visual="test")],0,d,2.9,clip_fps=30)
        assert not rows and rejected[0]["time_validation"]["reason"] == "OUT_OF_BOUNDS"


@pytest.mark.parametrize("fixed", [False, True], ids=["native", "fixed"])
@pytest.mark.parametrize("tail,reason", [
    pytest.param({"start_sec": 1, "end_sec": 2, "visual": "  "}, None, id="blank"),
    pytest.param({}, "INVALID_TIMESTAMP", id="empty-object"),
    pytest.param(None, "INVALID_ROW", id="null"),
    pytest.param("broken", "INVALID_ROW", id="not-object"),
    pytest.param({"start_sec": "?", "end_sec": 2, "dialogue": "saved"}, "INVALID_TIMESTAMP", id="bad-time"),
    pytest.param({"start_sec": 2, "end_sec": 1, "visual": "reverse"}, "REVERSED_INTERVAL", id="reverse"),
    pytest.param({"start_sec": 1, "end_sec": 912.5, "visual": "overrun"}, "OUT_OF_BOUNDS", id="overrun"),
])
def test_last_valid_chapter_ignores_invalid_tail(fixed, tail, reason):
    last = dict(start_sec="00:00", end_sec="00:03", visual="closing") if fixed else dict(
        start_sec=0, end_sec=763.0, visual="closing")
    items = [last, tail]
    original = json.dumps({"segments": items})
    if fixed:
        window = dict(start=240, end=242.9, clip_validation={"duration_sec": 2.88}, clip_fps=30)
        rows = retain_window_chapters(window, original, 242.9)
        rejected = window["unverified_chapters"]
        assert window["status"] == ("partial" if reason else "complete")
        assert window["calibrated_chapters"] == 1
        if reason == "REVERSED_INTERVAL":
            reason = "INVALID_INTERVAL"
        if reason == "INVALID_ROW":
            assert rejected[0]["time_validation"]["row_index"] == 2
    else:
        rows, capture = native_chapters(items, 762.9, None, None)
        check = capture["timeline_validation"]
        assert check["issue_counts"] == ({reason: 1} if reason else {})
        assert check["status"] == ("partial" if reason else "valid")
        rejected = capture.get("unverified_chapters", [])
    expected = [reason] if reason and (fixed or reason != "INVALID_ROW") else []
    assert [r["time_validation"]["reason"] for r in rejected] == expected
    if rejected and isinstance(tail, dict):
        assert rejected[0]["time_validation"]["original"] == [tail.get("start_sec"), tail.get("end_sec")]
    row, = rows
    assert row.visual == "closing" and row.end_sec == (242.9 if fixed else 762.9)
    timing = row.time_validation
    assert timing["status"] == "calibrated"
    assert timing["original"] == [last["start_sec"], last["end_sec"]]
    assert timing["adjusted_clip_seconds"] == pytest.approx([0, 2.9 if fixed else 762.9])
    assert timing["reason"] == ("ENCODED_END+" if fixed else "") + "INTEGER_END_ROUNDING"
    assert json.dumps({"segments": items}) == original


@pytest.mark.parametrize("fixed", [False, True], ids=["native", "fixed"])
@pytest.mark.parametrize("end", [763, 780, 912.5])
def test_last_valid_chapter_never_promotes_interior_or_overrun(fixed, end):
    items = [dict(start_sec=0, end_sec=end, visual="first"), None]
    if end == 763:
        items.append(dict(start_sec=701, end_sec=762.9, dialogue="123456"))
    items.append(dict(start_sec=0, end_sec=1, visual=""))
    if fixed:
        window = dict(start=0, end=762.9, clip_validation={"duration_sec": 762.9})
        rows = retain_window_chapters(window, json.dumps({"segments": items}), 762.9)
        rejected = window["unverified_chapters"]
        assert window["calibrated_chapters"] == 0
    else:
        rows, capture = native_chapters(items, 762.9, None, None)
        rejected = capture["unverified_chapters"]
    assert [row.dialogue for row in rows] == (["123456"] if end == 763 else [])
    assert rejected[0]["time_validation"]["original"] == [0, end]
    assert rejected[0]["time_validation"]["reason"] == "OUT_OF_BOUNDS"


def test_last_valid_chapter_combines_first_frame_and_tail_corrections():
    items = [dict(start_sec=-.04, end_sec=1, dialogue="voice"), None, {}]
    window = dict(start=240, end=240.75, clip_validation={"duration_sec": .75}, clip_fps=25)
    row, = retain_window_chapters(window, json.dumps({"segments": items}), 240.75)
    assert (row.start_sec, row.end_sec) == (240, 240.75)
    assert row.time_validation["reason"] == "FIRST_FRAME_OFFSET+INTEGER_END_ROUNDING"
    assert [c["time_validation"]["reason"] for c in window["unverified_chapters"]] == [
        "INVALID_ROW", "INVALID_TIMESTAMP"]


@pytest.mark.parametrize("fixed", [False, True], ids=["native", "fixed"])
def test_last_valid_chapter_ignores_out_of_order_overrun(fixed):
    items = [dict(start_sec=4, end_sec=6, visual="first"),
             dict(start_sec=6, end_sec=763, visual="closing"),
             dict(start_sec=2, end_sec=763, visual="out of order")]
    if fixed:
        window = dict(start=0, end=762.9, clip_validation={"duration_sec": 762.9})
        rows = retain_window_chapters(window, json.dumps({"segments": items}), 762.9)
        rejected = window["unverified_chapters"]
    else:
        rows, capture = native_chapters(items, 762.9, None, None)
        rejected = capture["unverified_chapters"]
    assert [r.visual for r in rows] == ["first", "closing"]
    assert rows[-1].end_sec == 762.9
    assert [r["visual"] for r in rejected] == ["out of order"]
    assert rejected[0]["time_validation"]["reason"] == "OUT_OF_BOUNDS"


def test_last_valid_chapter_preserves_empty_row_diagnostics():
    items = [dict(start_sec=0, end_sec=120, dialogue="closing"),
             dict(start_sec=1, end_sec=120, visual=" "), None]
    window = dict(start=120, end=240, clip_validation={"duration_sec": 119.96}, clip_fps=25)
    row, = retain_window_chapters(window, json.dumps({"segments": items}), 240)
    assert row.end_sec == 240 and row.time_validation["reason"] == "ENCODED_END"
    assert [c["time_validation"]["reason"] for c in window["unverified_chapters"]] == [
        "OUT_OF_BOUNDS", "INVALID_ROW"]


def test_last_valid_chapter_can_still_round_up_from_inside_clip():
    items = [dict(start_sec=0, end_sec=70, visual="first"),
             dict(start_sec=70, end_sec=83, visual="closing"),
             dict(start_sec=3, end_sec=84, visual="out of order")]
    window = dict(start=0, end=83.617, clip_validation={"duration_sec": 83.617})
    rows = retain_window_chapters(window, json.dumps({"segments": items}), 83.617)
    assert [(r.start_sec, r.end_sec) for r in rows] == [(0, 70), (70, 83.617)]
    assert rows[-1].time_validation["original"] == [70, 83]
    assert rows[-1].time_validation["reason"] == "INTEGER_END_ROUNDING"
    assert window["unverified_chapters"][0]["time_validation"]["original"] == [3, 84]


@pytest.mark.parametrize("fixed", [False, True], ids=["native", "fixed"])
@pytest.mark.parametrize("intervals,calibrated,rejected", [
    pytest.param([(0, 700), (700, 763)], 1, None, id="normal"),
    pytest.param([(0, 700), (700, 763), (100, 200)], 1, None, id="earlier"),
    pytest.param([(0, 700), (700, 763), (600, 720)], 1, None, id="earlier-overlap"),
    pytest.param([(0, 700), (700, 763), (730, 750)], None, 1, id="later-overlap"),
    pytest.param([(0, 700), (700, 763), (100, 200), (750, 762.9)], None, 1, id="later-after-earlier"),
    pytest.param([(730, 750), (0, 700), (700, 763)], None, 2, id="later-listed-first"),
    pytest.param([(0, 700), (700, 763), (700, 762.9)], None, 1, id="same-start"),
    pytest.param([(0, 300), (400, 763), (300, 763)], 2, 1, id="competing-ends"),
    pytest.param([(0, 700), (700, 763), (750, 710)], 1, 2, id="reversed-interval"),
    pytest.param([(0, 700), (700, 780), (100, 200)], None, 1, id="overrun-780"),
    pytest.param([(0, 700), (700, 912.5), (100, 200)], None, 1, id="overrun-912"),
])
def test_chapter_order_at_endpoint(fixed, intervals, calibrated, rejected):
    items = [dict(start_sec=a, end_sec=b, visual=f"scene {i}") for i, (a, b) in enumerate(intervals)]
    raw = json.dumps({"segments": items})
    offset = 240 if fixed else 0
    rows, capture = native_chapters(items, 762.9, None, None, clip=fixed)
    if fixed:
        window = dict(start=offset, end=offset + 762.9, clip_validation=capture["timeline_validation"])
        rows = retain_window_chapters(window, raw, window["end"])
        bad = window["unverified_chapters"]
        assert window["calibrated_chapters"] == int(calibrated is not None)
    else:
        bad = capture.get("unverified_chapters", [])
    assert json.dumps({"segments": items}) == raw
    expected = [i for i in range(len(items)) if i != rejected]
    if fixed:
        expected.sort(key=lambda i: intervals[i][0])
    assert [row.visual for row in rows] == [items[i]["visual"] for i in expected]
    for row, i in zip(rows, expected):
        a, b = intervals[i]
        assert row.start_sec == offset + a
        assert row.end_sec == offset + (762.9 if i == calibrated else b)
        timing = row.time_validation or {}
        if i == calibrated:
            assert timing["status"] == "calibrated" and timing["reason"] == "INTEGER_END_ROUNDING"
            assert timing["original"] == timing["original_clip_seconds"] == [a, b]
            assert timing["adjusted_clip_seconds"] == [a, 762.9]
        else:
            assert timing.get("status") != "calibrated"
    if rejected is None:
        assert not bad
        if len(items) == 3:
            assert capture["timeline_validation"]["issue_counts"]["ROW_ORDER"] == 1
    else:
        chapter, = bad
        a, b = intervals[rejected]
        assert chapter["visual"] == items[rejected]["visual"]
        assert chapter["time_validation"]["original"] == [a, b]
        reason = "OUT_OF_BOUNDS" if a < b else ("INVALID_INTERVAL" if fixed else "REVERSED_INTERVAL")
        assert chapter["time_validation"]["reason"] == reason


@pytest.mark.parametrize("later", [False, True])
def test_chapter_order_inside_physical_end(later):
    items = [dict(start_sec=0, end_sec=70, visual="opening"),
             dict(start_sec=70, end_sec=83, visual="candidate"),
             dict(start_sec=3, end_sec=20, visual="earlier")]
    if later:
        items.append(dict(start_sec=83, end_sec=83.617, visual="later"))
    window = dict(start=0, end=83.617, clip_validation={"duration_sec": 83.617})
    rows = retain_window_chapters(window, json.dumps({"segments": items}), 83.617)
    assert not window["unverified_chapters"] and len(rows) == len(items)
    assert rows[2].visual == "candidate" and rows[2].end_sec == (83 if later else 83.617)
    assert window["calibrated_chapters"] == int(not later)


def test_chapter_order_survives_native_cache_read(tmp_path, monkeypatch):
    svc, result, chunk = native(tmp_path, monkeypatch, [(0, 700), (700, 763), (100, 200)])
    assert chunk["timeline_validation"]["issue_counts"] == {"ROW_ORDER": 1}
    assert chunk["analysis_status"]["partial"] and chunk["analysis_coverage"]["complete"]
    closing, = svc.read_timeline_chunk(result["cache_key"], 720, 760)["segments"]
    assert closing["visual"] == "scene 1" and closing["end_sec"] == 762.9
    assert closing["time_validation"]["original"] == [700, 763]

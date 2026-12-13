import json
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from video_manager import desk_video, history, video_gui
from video_mcp.config import Settings
from video_mcp.service import VideoMCPService


def desktop(tmp_path, monkeypatch, answers, duration=5):
    media = tmp_path / "fixture.mp4"
    media.write_bytes(b"media")
    cfg = SimpleNamespace(data_dir=tmp_path)
    settings = Settings("gemini-4-hydrogen", tmp_path / "cache", 6000, "", "ffmpeg", "ffprobe", "yt-dlp")
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "offline")
    calls = []
    replies = iter(answers)

    def probe(argv):
        assert argv[0] == "ffprobe"
        return CompletedProcess(argv, 0, json.dumps({"format": {"duration": duration}, "streams": []}), "")

    def caller(key, model, *args, request_receipts, **kw):
        calls.append(model)
        raw = next(replies)
        if isinstance(raw, Exception):
            raise raw
        request_receipts.append({"profile": "free", "model": model})
        return raw

    svc = VideoMCPService(settings, runner=probe, gemini_caller=caller)
    monkeypatch.setattr(desk_video, "quiet_runner", probe)
    monkeypatch.setattr(desk_video, "desktop_service", lambda _: (svc, svc))
    monkeypatch.setattr("video_mcp.adaptive.encode_clip", lambda *_: media)
    return svc, calls, cfg, {"source": str(media), "fps": 2}


def test_t17_text_and_chapters_survive_history(tmp_path, monkeypatch):
    text = "独奏开始\n" + "真实文字 " * 10000 + "末行\nBearer abcdefg"
    rows = [{"start_sec": "03:00", "end_sec": "03:10", "visual": "远景", "dialogue": "您好",
             "bgm_and_audio": "钢琴", "tags": ["人物"]},
            {"start_sec": "?", "end_sec": 30, "inference_notes": "推测", "sync_notes": "同步"}]
    svc, calls, cfg, payload = desktop(tmp_path, monkeypatch, [text, json.dumps({"segments": rows})])
    for i in range(2):
        payload["focus"] = f"focus{i}"
        report = desk_video.run_analysis(cfg, payload)
        replay = desk_video.run_analysis(cfg, payload)
        assert replay["cache_hits"] == 1 and len(calls) == i + 1
        key = report["segments"][0]["cache_key"]
        chunk = svc.read_timeline_chunk(key, content_offset=0)  # Legacy continuation contract.
        if "content_text" in chunk:
            pages = [chunk["content_text"]]
            while chunk["next_content_offset"] is not None:
                chunk = svc.read_timeline_chunk(key, content_offset=chunk["next_content_offset"])
                pages.append(chunk["content_text"])
            chunk = json.loads("".join(pages))
            assert chunk["raw_model_output"] == text
        assert chunk["analysis_status"] == replay["analysis_status"] == dict(
            content_available=True, content_completed=True, timeline_verified=False, failed_windows=0, partial=True)
        assert chunk["analysis_coverage"] == {"complete": False, "unanalyzed_ranges": [[0,5]]}
        visual = video_gui.visual_report(history.load_job(tmp_path, replay["job_id"]))
        assert "有内容 · 时间未验证" in visual
        if i == 0:
            assert text.split("Bearer")[0] in visual and "abcdefg" not in visual
            assert svc.cache.load(key).raw_model_output == text
        else:
            for part in ("第 1 章", "03:00–03:10（未验证）", "画面 · 远景", "对白 · 您好", "音频 · 钢琴",
                         "第 2 章", "?–30（未验证）", "音画同步 · 同步", "推断 · 推测", "标签 · 人物"):
                assert part in visual
        print("T17", i, replay["analysis_status"], len(visual), "calls", len(calls))


def test_t16_t17_mixed_windows(tmp_path, monkeypatch):
    svc, calls, cfg, payload = desktop(tmp_path, monkeypatch, [
        '{"segments":[{"start_sec":0,"end_sec":2,"visual":"verified"}]}', "Full plain text", "00:00–00:01"])
    svc.update_runtime_preferences(profile_analysis={"free": {"adaptive_sampling": True, "segment_duration_sec": 2}})
    report = desk_video.run_analysis(cfg, {**payload, "adaptive": True})
    assert report["analysis_coverage"] == {"complete": False, "unanalyzed_ranges": [[2,5]]}
    assert not report["analysis_status"]["content_completed"]
    assert report["analysis_status"]["failed_windows"] == 1 and report["analysis_status"]["partial"]
    assert not report["analysis_status"]["timeline_verified"]
    assert "Full plain text" in video_gui.visual_report(report) and len(calls) == 3
    print("T16/T17", report["analysis_status"], report["analysis_coverage"])


@pytest.mark.parametrize("text", ["", "00:01", '{"segments":[{"start_sec":0,"end_sec":1,"visual":" "}]}'])
def test_t16_no_empty_success(tmp_path, monkeypatch, text):
    _, calls, cfg, payload = desktop(tmp_path, monkeypatch, [text])
    with pytest.raises(desk_video.OperationError, match="no analysis content"):
        desk_video.run_analysis(cfg, payload)
    assert len(calls) == 1 and not history.rows_in_period(tmp_path, "今日")


def test_mixed_native_history_keeps_time_lookup_separate_from_completion(tmp_path, monkeypatch):
    raw = json.dumps({"segments":[dict(start_sec=0,end_sec=4,visual="前段"),
                                  dict(start_sec=4,end_sec=780,visual="尾章")]})
    _, calls, cfg, payload = desktop(tmp_path, monkeypatch, [raw])
    report = desk_video.run_analysis(cfg, payload)
    text = video_gui.visual_report(history.load_job(tmp_path, report["job_id"]))
    assert len(calls) == 1 and report["chapter_count"] == 2
    for value in ("内容分析完成","仅已验证章节可检索","时间轴覆盖不完整","前段","尾章","4–780（未验证）"):
        assert value in text
    assert "时间轴无法用于检索" not in text

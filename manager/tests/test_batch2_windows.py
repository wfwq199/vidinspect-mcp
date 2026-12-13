import csv

import pytest

from test_batch2_reports import desktop
from video_manager import desk_video, history, video_gui
from video_mcp.gemini_profiles import ProfileError


def test_t26_preview_history_cache_and_csv(tmp_path, monkeypatch):
    _, calls, cfg, payload = desktop(tmp_path, monkeypatch, [
        '{"segments":[{"start_sec":0,"end_sec":1,"visual":"start"},{"start_sec":1,"end_sec":2,"visual":"middle"}]}',
        "Plain text",
        '{"segments":[{"start_sec":0,"end_sec":1,"visual":"end"},{"start_sec":5,"end_sec":6,"visual":"unverified"}]}',
    ])
    payload.update(adaptive=True, segment_duration_sec=2, fps=1.25)
    preview = desk_video.run_analysis(cfg, payload, just_probe=True)
    assert not calls and preview["estimated_frames"] == 8
    assert [(w["start"], w["end"]) for w in preview["plan"]] == [(0,2), (2,4), (4,5)]
    first = desk_video.run_analysis(cfg, payload)
    hit = desk_video.run_analysis(cfg, payload)
    assert len(calls) == 3
    for report in (preview, first, hit):
        assert report["planned_windows"] == len(report["plan"]) == 3
        assert "计划窗口 3 个" in video_gui.visual_report(report)
    for report, count in [(first, 3), (hit, 0)]:
        text = video_gui.visual_report(report)
        assert f"模型请求 {count} 次" in text and "报告章节 4 个" in text
    rows = history.rows_in_period(tmp_path, "今日")
    stats = [(r["segments"], r["generate_requests"], r["chapter_count"], r["cache_hits"]) for r in rows]
    print("T26 preview", preview["plan"], "history (windows,requests,chapters,hits)", stats)
    assert stats == [(3,0,4,3), (3,3,4,0)]
    assert history.aggregate(rows)["cache_rate"] == .5
    output = tmp_path / "usage.csv"
    history.export_csv(output, rows)
    with output.open(encoding="utf-8-sig") as f:
        assert [row["chapter_count"] for row in csv.DictReader(f)] == ["4","4"]


@pytest.mark.parametrize("stage,expected", [("generate_content", 2), ("files_upload", 1), ("usage_ledger", 1)])
def test_t26_failed_and_unsubmitted_windows(tmp_path, monkeypatch, stage, expected):
    error = ProfileError("Stopped")
    error.video_stage = stage
    _, calls, cfg, payload = desktop(tmp_path, monkeypatch, ['{"summary":"readable"}', error])
    report = desk_video.run_analysis(cfg, {**payload, "adaptive":True, "segment_duration_sec":2})
    assert report["plan"][1]["error"]["stage"] == stage
    assert len(calls) == 2 and report["plan"][2]["skipped"]
    assert report["planned_windows"] == 3 and report["generate_requests"] == expected
    assert report["chapter_count"] == 0 and report["analysis_status"]["failed_windows"] == 1

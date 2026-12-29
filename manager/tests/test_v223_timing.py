import json
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]/"src"))
from video_manager.events import child_event

def test_timing_fields_are_allowlisted():
    raw = dict(diagnostic_id="a"*32,tool="inspect_video",outcome="error",elapsed_sec=4,
               stages_sec={"generate_content":2.5,"model_selection":0.1,"complexity":0.2,"secret":123,"media_processing":0.3},
               cache_key="b"*20 + "-w1",task_id="c"*32,
               failed_stage="generate_content",cookie="private")
    def event():
        return child_event("mcp","VIDEO_TIMING "+json.dumps(raw))
    assert "generate_content=2.5000" in event() and "failed_stage=generate_content" in event()
    assert "model_selection=0.1000" in event() and "complexity" not in event()
    assert "secret" not in event() and "private" not in event()
    assert "task_id=" + "c"*32 in event() and "cache_key=" + "b"*20 + "-w1" in event()
    assert "media_processing=0.3000" in event()
    raw["task_id"]="private"
    assert "task_id=" not in event() and "private" not in event()
    raw["diagnostic_id"]="invalid private"
    assert event() is None

def test_timeline_report_warning_and_manager_diagnostic():
    from video_manager.video_gui import visual_report
    key = "a" * 32
    report = dict(scope=[0,10],duration=10,source_fps=30,estimated_frames=40,job_id=1,
                  local_analysis_frames=0,cache_hits=1,elapsed=0.2,segments=[],timeline=[],
                  timeline_validation={"status":"invalid","issue_counts":{"OUT_OF_BOUNDS":1},"diagnostic_id":key})
    message = visual_report(report)
    assert "OUT_OF_BOUNDS" in message and key in message
    row = dict(tool="read_timeline_chunk",outcome="error",diagnostic_id=key,elapsed_sec=.01,
               stages_sec={},failed_stage="timeline_validation")
    event = child_event("mcp","VIDEO_TIMING "+json.dumps(row))
    assert key in event and "failed_stage=timeline_validation" in event


def test_partial_timeline_shows_unanalyzed_range():
    from video_manager.video_gui import visual_report

    report = dict(scope=[0, 120], duration=120, source_fps=30, estimated_frames=480, job_id=1,
                  local_analysis_frames=0, cache_hits=1, elapsed=0.2, segments=[], timeline=[],
                  global_analysis_defaults={"segment_duration_sec": 120}, requested_analysis={},
                  effective_analysis=dict(gemini_video_model="gemini-3.5-flash-lite", video_fps=4,
                                          media_resolution="medium", thinking_level="medium",
                                          analysis_method="fixed_segments", segment_duration_sec=60),
                  timeline_validation={"status": "valid"},
                  analysis_coverage={"complete": False, "unanalyzed_ranges": [[60, 120]]})
    message = visual_report(report)
    assert "分析部分完成" in message and "01:00.000–02:00.000" in message
    assert "固定物理分段 · 每段 60 秒" in message
    report["effective_analysis"]["analysis_method"] = "native"
    assert "模型时间戳可能偏移" in visual_report(report)


def test_manager_desktop_analysis_still_saves_and_reuses_report_synchronously(tmp_path, monkeypatch):
    from subprocess import CompletedProcess
    from types import SimpleNamespace

    from video_manager import desk_video
    from video_mcp.config import Settings
    from video_mcp.service import VideoMCPService

    media = tmp_path / "desktop-fixture.mp4"
    media.write_bytes(b"offline video fixture")
    cache = tmp_path / "video-cache"
    settings = Settings("gemini-4-hydrogen", cache, 6000, "", "ffmpeg", "ffprobe", "yt-dlp")
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "synthetic-desktop-key")
    calls = []

    def probe(argv):
        assert argv[0] == "ffprobe"
        return CompletedProcess(argv, 0, '{"format":{"duration":8},"streams":[]}', "")

    def caller(_key, model, source, *_args, **kwargs):
        calls.append((model, source, kwargs["video_fps"]))
        return '{"summary":"Desktop acceptance","segments":[{"start_sec":0,"end_sec":8,"visual":"fixture scene"}]}'

    service = VideoMCPService(settings, runner=probe, gemini_caller=caller)
    monkeypatch.setattr(desk_video, "quiet_runner", probe)
    monkeypatch.setattr(desk_video, "desktop_service", lambda _config: (service, service))
    config = SimpleNamespace(data_dir=tmp_path)
    result = desk_video.run_analysis(config, {"source": str(media), "fps": 2.5})
    replay = desk_video.run_analysis(config, {"source": str(media), "fps": 2.5})

    assert result["job_id"] > 0 and result["cache_hits"] == 0 and replay["cache_hits"] == 1
    assert result["timeline"][0]["visual"] == "fixture scene"
    assert result["segments"][0]["cache_key"] == replay["segments"][0]["cache_key"]
    assert calls == [("gemini-4-hydrogen", media, 2.5)]
    assert not (cache / "analysis-tasks").exists()

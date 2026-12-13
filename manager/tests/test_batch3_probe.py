from unittest.mock import Mock
from test_batch2_reports import desktop
from video_manager import desk_video
from video_mcp import analysis_preferences


def test_one_formal_probe_and_one_free_snapshot(tmp_path, monkeypatch):
    svc, calls, cfg, payload = desktop(tmp_path, monkeypatch, ["content"])
    monitor = Mock(wraps=svc.gemini_engine.runner)
    svc.gemini_engine.runner = monitor
    preview = Mock(wraps=desk_video.quiet_runner)
    monkeypatch.setattr(desk_video, "quiet_runner", preview)
    read = Mock(wraps=analysis_preferences.read_preferences_file)
    monkeypatch.setattr(analysis_preferences,"read_preferences_file",read)
    report = desk_video.run_analysis(cfg,payload)
    assert report["duration"] == 5 and read.call_count == 1
    assert monitor.call_count == 1 and preview.call_count == 0
    assert desk_video.run_analysis(cfg,payload)["cache_hits"] == 1
    assert monitor.call_count == len(calls) == 1 and not preview.called
    assert desk_video.run_analysis(cfg,payload,just_probe=True)["duration"] == 5
    assert preview.call_count == 1
    print("8.6 formal probes 1, cache +0, preview +1")


def test_desktop_proxy_guidance_is_scoped_to_video(tmp_path):
    import json
    from pathlib import Path
    import subprocess
    import sys

    cfg = tmp_path / "manager.json"
    root = Path(__file__).resolve().parents[1]
    cfg.write_text(json.dumps({"project": str(root.parent / "mcp"), "data_dir": str(tmp_path)}), encoding="utf8")
    for operation in ("probe-video", "keyframes"):
        proc = subprocess.run(
            [sys.executable, "-B", str(root / "backend_worker.py"), "--config", str(cfg), operation],
            input=json.dumps({"source": "https://127.0.0.1/video?token=private-fixture"}),
            capture_output=True, text=True, encoding="utf8", cwd=tmp_path, timeout=30, check=True,
        )
        msg = json.loads(proc.stdout)["error"]
        assert "地址受限" in msg and "private-fixture" not in msg and "127.0.0.1" not in msg

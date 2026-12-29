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


def test_desktop_frames_and_segmented_reports_share_the_backend_selection(tmp_path, monkeypatch):
    import json
    import pytest
    from pathlib import Path
    from subprocess import CompletedProcess
    from types import SimpleNamespace

    from video_manager.operations import OperationError
    from video_mcp import url_fetcher
    from video_mcp.config import Settings
    from video_mcp.service import VideoMCPService

    downloads, seen, probes = [], [], []
    url = "https://www.bilibili.com/video/BV1aB3cD5eF7"
    config = SimpleNamespace(data_dir=tmp_path)
    chosen = b"video"
    settings = Settings("gemini-4-hydrogen", tmp_path / "cache", 6000, "", "ffmpeg", "ffprobe", "yt-dlp")

    def run(argv):
        if argv[0] == "ffprobe":
            data = Path(argv[-1]).read_bytes()
            probes.append(data)
            streams = [dict(codec_type="video", codec_name="h264", width=160, height=96)]
            if data == b"both":
                streams.append(dict(codec_type="audio", codec_name="aac"))
            return CompletedProcess(argv, 0, json.dumps(dict(format=dict(duration=5), streams=streams)), "")
        if "--skip-download" in argv:
            return CompletedProcess(argv, 0, json.dumps(dict(acodec="aac", duration=5)), "")
        downloads.append(chosen)
        Path(argv[argv.index("-o") + 1]).write_bytes(chosen)
        return CompletedProcess(argv, 0, 'BV1aB3cD5eF7\t[{"acodec":"aac"}]', "")

    def model(key, model, path, *args, request_receipts, **kwargs):
        seen.append(path.read_bytes())
        request_receipts.append({"profile": "free", "model": model})
        return '{"summary":"Test","segments":[{"start_sec":0,"end_sec":5,"visual":"Test"}]}'

    monkeypatch.setenv("GEMINI_API_KEY_FREE", "offline")
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", lambda u: u)
    monkeypatch.setattr(url_fetcher, "validate_outbound_url", lambda u, **kw: u)
    monkeypatch.setattr(url_fetcher, "_run_ytdlp_with_ssrf_guard",
                        lambda build, *, runner: (runner(build("http://127.0.0.1:1")), []))
    monkeypatch.setattr("video_mcp.adaptive.encode_clip", lambda _, local, *a: local)
    service = VideoMCPService(settings, runner=run, gemini_caller=model)
    monkeypatch.setattr(desk_video, "desktop_service", lambda _: (service, service))
    monkeypatch.setattr(desk_video, "quiet_runner", run)
    _, visual, _, meta = desk_video.prepare_source(service, service, url, media_file=True)
    assert visual.read_bytes() == b"video" and not meta.has_audio and probes == [b"video"]
    analysis = dict(source=url, adaptive=True, api_profile="free")
    with pytest.raises(OperationError, match="未提交模型"):
        desk_video.run_analysis(config, analysis)
    assert not seen and downloads == [b"video", b"video"]
    chosen = b"both"
    desk_video.run_analysis(config, dict(analysis, adaptive=False))
    chosen = b"video"
    report = desk_video.run_analysis(config, analysis)
    assert report["kind"] == "url" and report["generate_requests"] == 1
    assert seen == [b"both", b"both"] and downloads == [b"video", b"video", b"both"]
    assert desk_video.run_analysis(config, analysis)["cache_hits"] == 1
    _, repaired, _, meta = desk_video.prepare_source(service, service, url, media_file=True)
    assert repaired.read_bytes() == b"both" and meta.has_audio
    assert len(seen) == 2 and len(downloads) == 3 and not (settings.cache_dir / "desktop-downloads").exists()

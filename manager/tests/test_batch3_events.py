import json
from types import SimpleNamespace
from time import monotonic

from video_manager.events import log_child, child_event
from video_mcp.gemini_diagnostics import GeminiDiagnostics
from video_mcp.tool_diagnostics import OperationInProgress, log_media_failure


def test_t20_t21_both_log_paths(tmp_path, capsys):
    from google.genai.errors import ClientError
    profile = SimpleNamespace(name="free", key="fixture-private")
    diag = GeminiDiagnostics("gemini-fixture", profile)
    event = diag.failure("generate_content", ClientError(400, {"error":{"status":"INVALID_ARGUMENT",
        "message":"video_metadata.fps: [FIELD_INVALID] fps must be less than or equal to 24\n原因 fixture-private"}}),
        monotonic())
    obj = json.loads(capsys.readouterr().err.split(" ",1)[1])
    assert obj["provider_max_fps"] == 24 and "fixture-private" not in str(obj)
    obj["request_id"] = {"unexpected":"object"}
    obj["retry_after"] = ["bad"]
    url = "https://example.test/movie/42?sig=fixture-private"
    log_media_failure(OperationInProgress("busy"), url)
    assert capsys.readouterr().err == ""
    log_media_failure(RuntimeError("failure"), url, SimpleNamespace(returncode=37,stderr="HTTP Error 503: 原因"))
    media = capsys.readouterr().err
    for destination in ("mcp", "analysis"):
        log_child(tmp_path, "mcp", "GEMINI_DIAGNOSTIC " + json.dumps(obj), destination=destination)
        log_child(tmp_path, "mcp", media, destination=destination)
        data = (tmp_path/"logs"/f"{destination}.log").read_text("utf8")
        for expected in (event.diagnostic_id, "原因", "FPS 上限 24", "INVALID_ARGUMENT", "ClientError",
                         "generate_content", "https://example.test/movie/42", "MEDIA_FETCH_FAILED", "503", "37"):
            assert expected in data
        assert "fixture-private" not in data and "unexpected" not in data
        print(destination, data)


def test_t20_timing_keeps_good_fields():
    for tool in ("probe_video","get_video_analysis_progress"):
        out = child_event("mcp","VIDEO_TIMING "+json.dumps({"tool":tool,"outcome":"error","diagnostic_id":"b"*32,
            "elapsed_sec":1,"failed_stage":[],"stages_sec":{"frame_sampling":.1,"input_validation":.2,"media_probe":"bad"}}))
        assert "frame_sampling=0.1000" in out and "input_validation=0.2000" in out and "bad" not in out


def test_t27_windows_reader_holds_log(tmp_path, monkeypatch):
    import os
    import pytest
    from video_manager import events

    if os.name != "nt":
        pytest.skip("Windows file sharing")
    monkeypatch.setattr(events, "MAX_LOG_BYTES", 1)
    active = tmp_path / "logs" / "mcp.log"
    previous = active.with_name("mcp.previous.log")
    events.emit(tmp_path, "mcp", "first")
    with active.open("rb") as reader:
        events.emit(tmp_path, "mcp", "while open")
        assert b"while open" in reader.read() and not previous.exists()
    events.emit(tmp_path, "mcp", "after close")
    assert b"while open" in previous.read_bytes() and b"after close" in active.read_bytes()
    print("T27 Windows sharing violation isolated, rotation after close OK")


def test_cache_diagnostic_reaches_both_logs_and_overview(tmp_path, capsys):
    from video_manager.events import latest_problem
    from video_mcp.media_storage import MediaCacheAccessDenied

    error = PermissionError("private-file")
    error.winerror = 32
    exc = MediaCacheAccessDenied("rename", error)
    line = capsys.readouterr().err
    event_id = exc.video_diagnostic_id
    timing = "VIDEO_TIMING " + json.dumps(dict(tool="zoom_in_frames", outcome="error",
        diagnostic_id=event_id, failed_stage="media_cache", elapsed_sec=1, stages_sec={"media_cache": 0.1}))
    for target in ("mcp", "analysis"):
        root = tmp_path / target
        log_child(root, "mcp", line, destination=target)
        log_child(root, "mcp", timing, destination=target)
        data = (root / "logs" / f"{target}.log").read_text("utf8")
        cache, trace = (json.loads(row)["event"] for row in data.splitlines())
        assert cache.startswith("VIDEO_CACHE_DIAGNOSTIC ")
        assert json.loads(cache.split(" ", 1)[1]) == json.loads(line.split(" ", 1)[1])
        assert "failed_stage=media_cache" in trace and "media_cache=0.1000" in trace
        summary = latest_problem(root)
        assert "占用" in summary and "32" in summary and event_id in summary
        assert "private-file" not in data + summary


def test_cache_event_validation_and_cleanup(tmp_path):
    from video_manager.events import latest_problem

    prefix = "VIDEO_CACHE_DIAGNOSTIC "
    row = dict(stage="media_cache", reason="read", diagnostic_id="a"*32, winerror=5, errno=13)
    for change in (dict(stage="other"), dict(reason="private"), dict(reason=[]),
                   dict(diagnostic_id="bad"), dict(diagnostic_id=None),
                   dict(winerror=True), dict(errno="private"), dict(errno=-1)):
        assert child_event("mcp", prefix + json.dumps(row | change)) is None
    assert child_event("mcp", prefix + "{") is None
    assert child_event("tunnel", prefix + json.dumps(row)) is None
    for reason, title in (("read", "读取"), ("cleanup", "清理"), ("rollback", "回滚")):
        root = tmp_path / reason
        entry = dict(row, reason=reason, path="private-file", url="private-url")
        if reason != "read":
            entry["diagnostic_id"] = None
        log_child(root, "mcp", prefix + json.dumps(entry))
        data = (root / "logs" / "mcp.log").read_text("utf8")
        summary = latest_problem(root)
        assert title in summary and "权限" in summary and "private" not in data + summary
        assert ("a"*32 in summary) == (reason == "read")

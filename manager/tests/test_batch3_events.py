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

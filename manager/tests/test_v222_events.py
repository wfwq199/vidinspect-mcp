import json
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from video_manager.events import child_diagnostic, emit, latest_problem, timing_event

BASE = {
    "diagnostic_id":"6ae749604ae1474b81121d73c2407e05","stage":"generate_content",
    "model":"gemini-3.5-flash-lite","profile":"free","attempt":1,"exception_class":"ServerError",
    "http_status":503,"google_status":"UNAVAILABLE","request_id":"req-7d4a","retry_after":"17",
    "elapsed":2.047,"occurred_at":"2026-12-08T18:09:53.571+08:00",
}


def test_manager_stores_structured_child_error(tmp_path):
    data=child_diagnostic("mcp", "GEMINI_DIAGNOSTIC "+json.dumps({
        **BASE,"headers":{"authorization":"synthetic-secret"},"raw":"raw secret",
    }))
    assert data==BASE
    emit(tmp_path,"mcp","Gemini 请求错误",diagnostic=data)
    payload=(tmp_path/"logs/mcp.log").read_text(encoding="utf-8")
    row=json.loads(payload)
    assert row["diagnostic"]==BASE and "raw secret" not in payload and "authorization" not in payload
    assert BASE["diagnostic_id"] in latest_problem(tmp_path)


def test_manager_refuses_forged_or_sensitive_child_diagnostics():
    prefix="GEMINI_DIAGNOSTIC "
    assert child_diagnostic("tunnel",prefix+json.dumps(BASE)) is None
    assert child_diagnostic("mcp","other log "+prefix+json.dumps(BASE)) is None
    assert child_diagnostic("mcp",prefix+"invalid") is None
    for field,value in (("request_id","AQ."+"x"*45),("request_id","https://secret.test/video"),
                        ("stage","failed /media"),("google_status","SECRET_STATUS"),
                        ("exception_class","Raw message with secret"),("elapsed",float("inf"))):
        decoded = child_diagnostic("mcp",prefix+json.dumps({**BASE,field:value}))
        if field in ("stage","exception_class"):
            assert decoded is None
        else:
            assert decoded["diagnostic_id"] == BASE["diagnostic_id"]
            assert decoded.get(field) is None and str(value) not in json.dumps(decoded)


def test_delivery_logs_keep_authorization_and_plan_codes_without_raw_errors(tmp_path):
    from video_manager.events import DELIVERY_PREFIX, log_child
    codes = ["FREE_OVERRIDE_AUTHORIZATION_REQUIRED", "MODEL_OVERRIDE_AUTHORIZATION_REQUIRED",
             "ACCESS_DENIED", "PLAN_NOT_FOUND", "PLAN_PARAMETER_MISMATCH", "PROFILE_POLICY_DENIED",
             "SEGMENT_INDEX_INVALID", "ANALYSIS_MODE_MISMATCH", "FORCE_REFRESH_NOT_ALLOWED"]
    for code in [*codes, "DYNAMIC_SECRET"]:
        log_child(tmp_path, "mcp", DELIVERY_PREFIX + json.dumps(dict(
            stage="failed", error_code=code, diagnostic_id=BASE["diagnostic_id"], raw="SECRET_TRACE")))
    log = (tmp_path/"logs/mcp.log").read_text(encoding="utf8")
    assert "SECRET" not in log
    records = [json.loads(json.loads(line)["event"][len(DELIVERY_PREFIX):]) for line in log.splitlines()]
    assert [item.get("error_code") for item in records] == [*codes, None]
    assert all(item["diagnostic_id"] == BASE["diagnostic_id"] for item in records)


def test_manager_keeps_missing_transport_fields_null():
    event={**BASE,"exception_class":"ReadTimeout","http_status":None,"google_status":None,
           "request_id":None,"retry_after":None}
    assert child_diagnostic("mcp","GEMINI_DIAGNOSTIC "+json.dumps(event))==event


def test_manager_frame_cleanup_does_not_replace_analysis_error(tmp_path, monkeypatch):
    from types import SimpleNamespace
    import pytest
    from video_manager.keyframes import analyze_frame
    from video_manager.operations import OperationError
    from video_mcp.config import Settings
    from video_mcp.gemini_profiles import GeminiProfiles

    path = tmp_path / "frame.png"
    path.write_bytes(b"synthetic frame")
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "synthetic-key")
    monkeypatch.setenv("GEMINI_API_KEY_PAID", "other-synthetic-key")
    settings = Settings("gemini-3.5-flash-lite", tmp_path, 6000, "", "ffmpeg", "ffprobe", "yt-dlp")
    registry = GeminiProfiles(settings, tmp_path / "runtime_prefs.json")
    service = SimpleNamespace(settings=settings,
                              get_runtime_preferences=lambda: {"profile_analysis": {
                                  "free": {"gemini_video_model": settings.gemini_video_model_free},
                              }},
                              gemini_admin=lambda: registry)
    monkeypatch.setattr("video_manager.keyframes.desktop_service", lambda _: (None, service))
    def fail_generation(**kwargs):
        raise TimeoutError("provider timed out. Cookie=synthetic-cookie")
    def fail_close():
        raise OSError("cleanup contains a secret")
    class Client:
        models = SimpleNamespace(generate_content=fail_generation)

        def __enter__(self):
            return self

        def __exit__(self, *_):
            self.close()

        def close(self):
            fail_close()

    monkeypatch.setattr("video_mcp.gemini_profiles.client_for", lambda *_a, **_k: Client())
    registry.policy.update(free_enabled=False, paid_enabled=True)
    with pytest.raises(OperationError, match="明确选择 Paid"):
        analyze_frame(SimpleNamespace(data_dir=tmp_path), {"path":str(path),"timestamp":0})
    registry.policy.update(free_enabled=True, paid_enabled=False)
    with pytest.raises(OperationError, match="stage=generate_content") as captured:
        analyze_frame(SimpleNamespace(data_dir=tmp_path), {"path":str(path),"timestamp":0})
    assert "exception_class=TimeoutError" in str(captured.value)
    assert "provider timed out." in str(captured.value)
    assert "synthetic-cookie" not in str(captured.value)

def test_plan_mismatch_timing_retains_only_safe_correlation_fields():
    event = {"tool":"inspect_video","outcome":"error","diagnostic_id":"a"*32,
             "stages_sec":{},"elapsed_sec":0.01,"failed_stage":"tool_execution",
             "analysis_key":"b"*20,"recomputed_key":"c"*20,"segment_index":1,
             "source":"https://example.invalid/?key=secret","api_key":"secret"}
    text = timing_event("VIDEO_TIMING " + json.dumps(event))
    assert event["diagnostic_id"] in text and "segment_index=1" in text
    assert "analysis_key=" + event["analysis_key"] in text
    assert "recomputed_key=" + event["recomputed_key"] in text
    assert "secret" not in text

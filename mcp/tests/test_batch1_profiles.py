import asyncio
from dataclasses import replace
import json
import pytest

from test_p0_p1 import fixture, report_caller, HYDROGEN
from test_batch1_budget import mock_success, fail_update
from video_mcp.gemini_profiles import PaidAuthorizationRequired, ProfileError
from video_mcp.server import build_mcp_server
from conftest import await_analysis


@pytest.mark.parametrize("options,code", [
    ({}, "PAID_AUTHORIZATION_REQUIRED"),
    ({"free_override_authorized": True}, "PAID_AUTHORIZATION_REQUIRED"),
    ({"api_profile": "paid", "free_override_authorized": True}, "PAID_AUTHORIZATION_REQUIRED"),
    ({"api_profile": "free"}, "FREE_OVERRIDE_AUTHORIZATION_REQUIRED"),
    ({"api_profile": "free", "paid_authorized": True}, "FREE_OVERRIDE_AUTHORIZATION_REQUIRED"),
    ({"api_profile": "free", "free_override_authorized": False, "force_refresh": True},
     "FREE_OVERRIDE_AUTHORIZATION_REQUIRED"),
    ({"api_profile": "free", "adaptive_sampling": True}, "FREE_OVERRIDE_AUTHORIZATION_REQUIRED"),
    ({"api_profile": "free", "free_override_authorized": "true"}, "INVALID_ARGUMENT"),
    ({"api_profile": "free", "free_override_authorized": 1}, "INVALID_ARGUMENT"),
])
def test_mcp_paid_default_rejects_before_submission(tmp_path, monkeypatch, options, code):
    calls = []
    svc, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch,
                            default_api_profile="paid", paid_enabled=True, daily_usd=0, monthly_usd=0)
    server = build_mcp_server(svc)
    monkeypatch.setattr(svc.analysis_tasks, "submit", lambda *_a, **_kw: pytest.fail("job submitted"))
    monkeypatch.setattr(svc, "_validate_source", lambda *_a, **_kw: pytest.fail("source accessed"))
    reply = asyncio.run(server.call_tool("inspect_video", {"source": str(media), **options}))
    assert reply.is_error and reply.structured_content["error_code"] == code
    if code == "FREE_OVERRIDE_AUTHORIZATION_REQUIRED":
        assert reply.structured_content["retryable"] is False
        assert "free_override_authorized" in reply.structured_content["suggested_action"]
    assert not calls and not svc.analysis_tasks.root.exists()
    assert not (tmp_path / "gemini_usage.sqlite3").exists()


@pytest.mark.parametrize("default,options,expected", [
    ("free", {}, "free"),
    ("free", {"api_profile": "free"}, "free"),
    ("paid", {"api_profile": "free", "free_override_authorized": True}, "free"),
    ("paid", {"api_profile": "paid", "paid_authorized": True}, "paid"),
])
def test_mcp_authorized_profile_routes_once(tmp_path, monkeypatch, default, options, expected):
    calls = []
    svc, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch,
                            default_api_profile=default, paid_enabled=True, daily_usd=0, monthly_usd=0)
    server = build_mcp_server(svc)
    rejected, result = asyncio.run(await_analysis(server.call_tool, {"source": str(media), **options}))
    assert not rejected and result["status"] == "completed"
    assert result["effective_analysis"]["api_profile"] == expected
    assert calls == [(expected, HYDROGEN)]


def test_mcp_free_override_cannot_enable_disabled_free(tmp_path, monkeypatch):
    calls = []
    svc, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch, default_api_profile="paid",
                            free_enabled=False, paid_enabled=True, daily_usd=0, monthly_usd=0)
    server = build_mcp_server(svc)
    reply = asyncio.run(server.call_tool("inspect_video", {
        "source": str(media), "api_profile": "free", "free_override_authorized": True}))
    assert reply.is_error and reply.structured_content["error_code"] == "GEMINI_PROFILE_ERROR"
    assert not calls and not svc.analysis_tasks.root.exists()


@pytest.mark.parametrize("value",[None,"","  \t ","env"])
def test_t24_t33_key_fallback_does_not_activate_paid(tmp_path,monkeypatch,value):
    calls = []
    svc,media,env = fixture(tmp_path,report_caller(calls),monkeypatch,paid_enabled=False)
    blank = tmp_path/".blank"
    blank.write_text("GEMINI_API_KEY_FREE='  '\nGEMINI_API_KEY_PAID=\n")
    svc.settings = replace(svc.settings,gemini_env_files=(blank,env))
    for name in ("free","paid"):
        if value is not None:
            monkeypatch.setenv("GEMINI_API_KEY_"+name.upper(),name+"-env" if value=="env" else value)
    registry = svc.gemini_admin()
    assert registry.policy["paid_enabled"] is False and registry.policy["default_api_profile"]=="free"
    assert [p.name for p in registry.active()] == ["free"]
    assert registry.select("paid") is None
    for name in ("free","paid"):
        assert registry.credentials[name].key == name+("-env" if value=="env" else "-test-key")
    with pytest.raises(PaidAuthorizationRequired):
        svc.inspect_video(str(media),api_profile="paid")
    with pytest.raises(ProfileError,match="unavailable"):
        svc.inspect_video(str(media),api_profile="paid",paid_authorized=True)
    assert calls == []
    assert svc.inspect_video(str(media))["effective_analysis"]["api_profile"]=="free"
    assert calls == [("free",HYDROGEN)]
    env.write_text("GEMINI_API_KEY_PAID=only-paid-key\n")
    monkeypatch.delenv("GEMINI_API_KEY_FREE",raising=False)
    assert svc.gemini_admin().active()==[]
    assert svc.inspect_video(str(media))["engine_used"].startswith("local:")
    assert calls == [("free",HYDROGEN)]


@pytest.mark.parametrize("policy",[{"paid_enabled":True},{"paid_enabled":"false"},
    {"paid_enabled":True,"daily_usd":False,"monthly_usd":0},
    {"paid_enabled":True,"daily_usd":0,"monthly_usd":None},
    {"paid_enabled":True,"daily_usd":"invalid-value","monthly_usd":1},None])
def test_t33_unknown_policy_never_calls_paid(tmp_path,monkeypatch,policy):
    svc,media,steps = mock_success(monkeypatch,tmp_path)
    path = tmp_path/"runtime_prefs.json"
    path.write_text(json.dumps({"gemini_profiles":policy}) if policy is not None else "{")
    monkeypatch.setenv("GEMINI_API_KEY_PAID"," ")
    with pytest.raises(ProfileError,match="Cannot verify") as err:
        svc.inspect_video(str(media),api_profile="paid",paid_authorized=True)
    assert "invalid-value" not in str(err.value) and not steps


def test_t24_t32_t33_authorized_plan_blank_env_and_ledger_failure(tmp_path,monkeypatch):
    svc,media,steps = mock_success(monkeypatch,tmp_path)
    monkeypatch.setenv("GEMINI_API_KEY_PAID"," ")
    assert svc.gemini_admin().policy["paid_enabled"] is True
    args = dict(api_profile="paid",staged_segments=True,adaptive_sampling=True,segment_duration_sec=2)
    with pytest.raises(PaidAuthorizationRequired):
        svc.inspect_video(str(media),**args)
    assert not steps
    plan = svc.inspect_video(str(media),paid_authorized=True,**args)
    key = plan["analysis_key"]
    fail_update(tmp_path)
    first = svc.inspect_video(analysis_key=key,segment_index=1)
    assert first["api_requests"][0]["ledger_status"]=="pending"
    assert steps.count("generate_content")==1
    previous = steps.copy()
    prefs = tmp_path/"runtime_prefs.json"
    original = prefs.read_bytes()
    prefs.write_text("{")
    with pytest.raises(ProfileError,match="Cannot verify"):
        svc.inspect_video(analysis_key=key,segment_index=2)
    assert svc.read_timeline_chunk(first["cache_key"])["segments"][0]["visual"] == "Saved evidence."
    prefs.write_bytes(original)
    assert svc.inspect_video(analysis_key=key,segment_index=2)["status"]=="failed"
    assert steps==previous

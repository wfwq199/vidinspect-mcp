from dataclasses import replace
import json

import pytest

from video_mcp.config import Settings
from video_mcp.gemini_profiles import PaidAuthorizationRequired, ProfileError
from video_mcp.service import VideoMCPService

LITE = "gemini-3.1-flash-lite"
FLASH = "gemini-3.8-flash"
NEON = "gemini-4-neon"
HYDROGEN = "gemini-4-hydrogen"


def fixture(tmp_path, caller, monkeypatch, **policy):
    monkeypatch.delenv("GEMINI_API_KEY_FREE", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY_PAID", raising=False)
    env_path = tmp_path / ".env"
    env_path.write_text("GEMINI_API_KEY_FREE=free-test-key\nGEMINI_API_KEY_PAID=paid-test-key\n")
    path = tmp_path / "runtime_prefs.json"
    path.write_text(json.dumps({"gemini_profiles": policy, "video_fps": 4}))
    media = tmp_path / "video.mp4"
    media.write_bytes(b"temporary mocked video")
    settings = Settings(HYDROGEN, tmp_path, 6000, "", "ffmpeg", "ffprobe", "yt-dlp",
                        gemini_env_files=(env_path,))
    return VideoMCPService(settings, gemini_caller=caller), media, env_path


def report_caller(calls):
    def caller(key, model, video, url, prompt, *, profile, request_receipts, **kwargs):
        calls.append((profile.name, model))
        request_receipts.append({"profile": profile.name, "model": model, "tokens": {"totalTokenCount": 17},
                                 "estimated_cost_usd": 0})
        return '{"summary": "A red video"}'
    return caller


def test_manual_models_use_separate_cache_and_hot_reload_keys(tmp_path, monkeypatch):
    calls = []
    service, media, env_path = fixture(tmp_path, report_caller(calls), monkeypatch)
    first = service.inspect_video(str(media), gemini_video_model=LITE)
    second = service.inspect_video(str(media), gemini_video_model=FLASH)
    cached = service.inspect_video(str(media), gemini_video_model=LITE)
    assert first["cache_key"] != second["cache_key"]
    assert cached["cache_key"] == first["cache_key"]
    assert cached["cache_hit"] and cached["api_requests"] == []
    assert cached["api_profiles"] == ["free"]
    assert calls == [("free", LITE), ("free", FLASH)]
    env_path.write_text("GEMINI_API_KEY_FREE=replaced-key\n")
    assert service.gemini_admin().credentials["free"].key == "replaced-key"


@pytest.mark.parametrize("status", [401, 429, 503, 504])
def test_gemini_errors_do_not_trigger_another_request(tmp_path, monkeypatch, status):
    calls = []

    class ApiError(Exception):
        code = status

    def caller(key, model, video, url, prompt, *, profile, **kwargs):
        calls.append(profile.name)
        raise ApiError(f"Invalid media payload. API key={key}")

    service, media, _ = fixture(tmp_path, caller, monkeypatch, paid_enabled=True, daily_usd=5, monthly_usd=10)
    with pytest.raises(ProfileError, match=fr"HTTP {status}") as caught:
        service.inspect_video(str(media))
    assert "Invalid media payload" in str(caught.value) and "free-test-key" not in str(caught.value)
    assert calls == ["free"]


def test_paid_only_still_needs_explicit_profile(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch, free_enabled=False, paid_enabled=True,
                                daily_usd=0.01, monthly_usd=0.01)
    with pytest.raises(PaidAuthorizationRequired):
        service.inspect_video(str(media))
    assert not calls
    service.inspect_video(str(media), api_profile="paid", paid_authorized=True)
    assert calls == [("paid", HYDROGEN)]
def test_configured_default_paid_still_requires_explicit_request(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch,
                                default_api_profile="paid", paid_enabled=True, daily_usd=0, monthly_usd=0)
    with pytest.raises(PaidAuthorizationRequired):
        service.inspect_video(str(media))
    assert not calls
    service.inspect_video(str(media), api_profile="paid", paid_authorized=True)
    assert calls == [("paid", HYDROGEN)]


def test_profile_settings_persist_independent_segment_defaults(tmp_path, monkeypatch):
    service, _, _ = fixture(tmp_path, report_caller([]), monkeypatch)
    profiles = {"free": {"adaptive_sampling": False, "segment_duration_sec": 65},
                "paid": {"adaptive_sampling": True, "segment_duration_sec": 40}}
    service.update_runtime_preferences(profile_analysis=profiles)
    assert service.get_runtime_preferences()["profile_analysis"] == {
        name: {**defaults, "gemini_video_model": HYDROGEN} for name, defaults in profiles.items()
    }
    service.update_runtime_preferences(profile_analysis={"paid": {"gemini_video_model": NEON}})
    service.update_runtime_preferences(profile_analysis={"paid": {"segment_duration_sec": ""}})
    assert service.get_runtime_preferences()["profile_analysis"] == {
        "free": {**profiles["free"], "gemini_video_model": HYDROGEN},
        "paid": {"adaptive_sampling": True, "gemini_video_model": NEON},
    }


def test_explicit_profile_uses_policy_and_isolates_cache(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch, paid_enabled=True, daily_usd=0, monthly_usd=0)
    path = tmp_path / "runtime_prefs.json"
    original = path.read_bytes()
    args = dict(gemini_video_model=LITE, video_fps=9.125, media_resolution="high",
                thinking_level="high", detail="low", start_time=5, end_time=15)
    free = service.inspect_video(str(media), api_profile="free", **args)
    paid = service.inspect_video(str(media), api_profile="paid", paid_authorized=True, **args)
    default = service.inspect_video(str(media), **args)
    assert free["cache_key"] == default["cache_key"] and default["cache_hit"]
    assert paid["cache_key"] != free["cache_key"]
    for key in ("gemini_video_model", "video_fps", "media_resolution", "thinking_level"):
        assert paid["effective_analysis"][key] == args[key]
    assert paid["effective_analysis"]["api_profile"] == paid["api_requests"][0]["profile"] == "paid"
    assert "detail" not in paid["effective_analysis"] and path.read_bytes() == original
    assert not any(secret in json.dumps(paid) for secret in ("free-test-key", "paid-test-key"))
    policy = service.gemini_admin().policy
    service.update_gemini_policy({**policy, "paid_enabled": False})
    with pytest.raises(ProfileError):
        service.inspect_video(str(media), api_profile="paid", paid_authorized=True, **args)
    assert calls == [("free", LITE), ("paid", LITE)]


def test_profile_defaults_inherit_unset_fields_and_allow_one_call_override(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch, paid_enabled=True, daily_usd=0, monthly_usd=0)
    free_defaults = dict(gemini_video_model=LITE, video_fps=2, thinking_level="low")
    paid_defaults = dict(gemini_video_model=NEON, video_fps=8, thinking_level="high", media_resolution="high")
    service.update_runtime_preferences(media_resolution="medium", profile_analysis={"free": free_defaults})
    service.update_runtime_preferences(profile_analysis={"paid": paid_defaults})
    path = tmp_path / "runtime_prefs.json"
    defaults = path.read_bytes()
    free = service.inspect_video(str(media))
    paid = service.inspect_video(str(media), api_profile="paid", paid_authorized=True)
    override = service.inspect_video(str(media), api_profile="free", video_fps=6, detail="balanced",
                                     media_resolution="low", gemini_video_model=FLASH, thinking_level="medium")
    for key, value in {**free_defaults, "media_resolution": "medium"}.items():
        assert free["effective_analysis"][key] == value
    for key, value in paid_defaults.items():
        assert paid["effective_analysis"][key] == value
    assert {k: override["effective_analysis"][k] for k in paid_defaults} == dict(
        gemini_video_model=FLASH, video_fps=6, media_resolution="low", thinking_level="medium")
    restarted = VideoMCPService(service.settings, gemini_caller=report_caller(calls))
    assert restarted.get_runtime_preferences()["profile_analysis"] == {"free": free_defaults, "paid": paid_defaults}
    assert restarted.inspect_video(str(media))["cache_key"] == free["cache_key"]
    assert path.read_bytes() == defaults and calls == [("free", LITE), ("paid", NEON), ("free", FLASH)]


def test_free_only_rejects_paid_even_when_both_keys_exist(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    with pytest.raises(ProfileError):
        service.inspect_video(str(media), api_profile="paid", paid_authorized=True)
    assert calls == []


def test_focus_does_not_override_profile_default(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    result = service.inspect_video(str(media), video_fps=2)
    assert result["effective_analysis"]["gemini_video_model"] == HYDROGEN
    complex_ = service.inspect_video(str(media), focus="分析这部电影")
    assert complex_["effective_analysis"]["gemini_video_model"] == HYDROGEN
    manual = service.inspect_video(str(media), gemini_video_model=FLASH, focus="分析这部电影")
    assert manual["effective_analysis"]["gemini_video_model"] == FLASH
    assert calls == [("free", HYDROGEN), ("free", HYDROGEN), ("free", FLASH)]


def test_inherited_model_keeps_other_profile_parameters(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    path = tmp_path / "runtime_prefs.json"
    path.write_text(json.dumps({
        "profile_analysis": {"free": {"video_fps": 3},
                             "paid": {"gemini_video_model": NEON}},
    }), encoding="utf-8")
    settings = replace(service.settings, gemini_video_model_free=FLASH)
    service = VideoMCPService(settings, gemini_caller=report_caller(calls))
    result = service.inspect_video(str(media))
    assert result["effective_analysis"]["gemini_video_model"] == FLASH
    assert result["effective_analysis"]["video_fps"] == 3
    assert service.check_environment()["api_profiles"]["profiles"]["free"]["defaults"]["gemini_video_model"] == FLASH
    service.update_runtime_preferences(thinking_level="medium")
    assert service.get_runtime_preferences()["profile_analysis"]["paid"]["gemini_video_model"] == NEON
    persisted = json.loads(path.read_text(encoding="utf-8"))
    assert "gemini_video_model" not in persisted and "gemini_video_model" not in persisted["profile_analysis"]["free"]
    assert calls == [("free", FLASH)]


def test_profile_default_native_url_does_not_download_to_select_model(tmp_path, monkeypatch):
    calls = []
    service, _, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    url = "https://www.youtube.com/watch?v=offline-test"
    monkeypatch.setattr(service, "_validate_source", lambda *_a, **_kw: ("url", None, url))

    def unexpected_download(*_a, **_kw):
        raise AssertionError("Using the Profile default must not download the video")

    monkeypatch.setattr("video_mcp.url_fetcher.download_video", unexpected_download)
    result = service.inspect_video(url)
    assert result["effective_analysis"]["gemini_video_model"] == HYDROGEN
    assert calls == [("free", HYDROGEN)]


def test_local_and_disabled_default_make_no_cloud_calls(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    manual = service.inspect_video(str(media), engine="local")
    service.update_gemini_policy({"disabled_models": [HYDROGEN]})
    with pytest.raises(ProfileError, match="disabled"):
        service.inspect_video(str(media))
    assert manual["engine_used"].startswith("local:")
    assert not calls


def test_independent_profile_flags_default_to_free(tmp_path, monkeypatch):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    service.update_gemini_policy({"free_enabled": True, "paid_enabled": True, "daily_usd": 0, "monthly_usd": 0})
    assert "mode" not in service.gemini_admin().policy
    assert service.inspect_video(str(media))["api_profiles"] == ["free"]
    assert service.inspect_video(str(media), api_profile="paid", paid_authorized=True)["api_profiles"] == ["paid"]
    assert calls == [("free", HYDROGEN), ("paid", HYDROGEN)]


@pytest.mark.parametrize("variable", ["GEMINI_API_KEY", "VERTEX_AI_KEY", "GOOGLE_API_KEY"])
def test_standalone_credentials_are_ignored(tmp_path, monkeypatch, variable):
    calls = []
    service, media, env_path = fixture(tmp_path, report_caller(calls), monkeypatch)
    env_path.write_text(f"{variable}=unclassified-key\n", encoding="utf-8")
    monkeypatch.setenv(variable, "standalone-process-key")
    assert service.gemini_admin().credentials == {}
    assert service.inspect_video(str(media))["engine_used"].startswith("local:")
    assert not calls


@pytest.mark.parametrize("mode", ["joint", "free_then_paid", "paid_only"])
def test_obsolete_policy_fields_do_not_select_paid(tmp_path, monkeypatch, mode):
    calls = []
    service, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch,
                                mode=mode, default_profile="paid", allow_paid_fallback=True)
    path = tmp_path / "runtime_prefs.json"
    original = path.read_bytes()
    assert service.gemini_admin().policy["paid_enabled"] is False
    assert service.inspect_video(str(media))["api_profiles"] == ["free"]
    with pytest.raises(ProfileError):
        service.inspect_video(str(media), api_profile="paid", paid_authorized=True)
    assert calls == [("free", HYDROGEN)]
    assert path.read_bytes() == original


def test_provider_contract_forwards_full_request_and_rejects_old_stub(tmp_path, monkeypatch):
    calls = []

    def provider(key, model, video, url, prompt, *, media_resolution, thinking_level, video_fps,
                 start_sec, end_sec, request_receipts, profile, profile_policy, usage):
        assert key == profile.key and profile.name == "free" and profile_policy["free_enabled"]
        assert usage is not None and request_receipts == []
        calls.append((media_resolution, thinking_level, video_fps, start_sec, end_sec))
        return '{"summary":"ok"}'

    service, media, _ = fixture(tmp_path, provider, monkeypatch)
    service.inspect_video(str(media), media_resolution="low", thinking_level="low", video_fps=2, start_time=1, end_time=2)
    assert calls == [("low", "low", 2, 1, 2)]
    service.gemini_engine.gemini_caller = lambda key, model, video, url, prompt: calls.append("unexpected")
    with pytest.raises(ProfileError, match="unexpected keyword argument"):
        service.inspect_video(str(media), video_fps=3)
    assert len(calls) == 1

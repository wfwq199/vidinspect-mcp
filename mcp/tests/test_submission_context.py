"""End-to-end checks for URL reports, pinned media and live submission policy."""
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess
from types import SimpleNamespace

import pytest

from test_p0_p1 import report_caller
from test_public_bv import URL, clips, setup_public
from video_mcp import gemini_profiles, native_delivery, url_fetcher as uf
from video_mcp.gemini_usage import Usage
from video_mcp.service import VideoMCPService

PLAN = dict(engine="gemini", adaptive_sampling=True, staged_segments=True, segment_duration_sec=3)


@pytest.mark.parametrize("change", ["before_upload", "after_upload", "profile", "model", "credential", "steady"])
def test_whole_video_commits_each_side_effect_separately(setup_public, monkeypatch, change):
    base, _, runner, _, _ = setup_public
    service = VideoMCPService(base.settings, runner=runner)
    runner.name, runner.audio = "silent", "none"
    other = VideoMCPService(service.settings, runner=runner)
    events = []

    def invalidate():
        runner.info.update(acodec="aac")
        assert other.probe_video(URL)["has_audio"]

    def upload(*, file):
        assert Path(file).read_bytes() == runner.clips["silent"].read_bytes()
        events.append("upload")
        if change == "after_upload":
            invalidate()
        elif change == "profile":
            other.update_gemini_policy(dict(free_enabled=False))
        elif change == "model":
            other.update_gemini_policy(dict(disabled_models=[base.settings.gemini_video_model_free]))
        elif change == "credential":
            service.settings.gemini_env_files[0].write_text("GEMINI_API_KEY_FREE=test-rotated\n")
        return SimpleNamespace(state="ACTIVE", name="temp", mime_type="video/mp4", uri="https://offline.invalid/media")

    def generate(**kwargs):
        events.append("generate")
        invalidate()
        return SimpleNamespace(text='{"summary":"A synthetic clip."}', usage_metadata=None)

    def client(profile):
        if change == "before_upload":
            invalidate()
        return SimpleNamespace(files=SimpleNamespace(upload=upload, delete=lambda **kw: events.append("delete")),
                               models=SimpleNamespace(generate_content=generate))

    monkeypatch.setattr(gemini_profiles, "client_for", client)
    if change == "steady":
        assert service.inspect_video(URL, engine="gemini")["result_status"] == "saved"
        assert events == ["upload", "generate", "delete"]
        assert Usage(service.settings.cache_dir).summary()["daily"][0]["successful"] == 1
    else:
        denied = uf.MissingAudioTrack if change.endswith("upload") else gemini_profiles.ProfileError
        with pytest.raises(denied):
            service.inspect_video(URL, engine="gemini")
        assert events == ([] if change == "before_upload" else ["upload", "delete"])
        assert Usage(service.settings.cache_dir).summary()["daily"] == []
    assert len(runner.commands) == 1


@pytest.mark.parametrize("new_context", ["test-second", ""])
def test_context_switch_preserves_history_but_not_permission_to_submit(setup_public, new_context):
    base, _, runner, calls, _ = setup_public

    def boot(selector):
        settings = replace(base.settings, public_bv_cache=False, ytdlp_cookies_from_browser=selector)
        return VideoMCPService(settings, runner=runner, gemini_caller=report_caller(calls))

    original = boot("test-first")
    report = original.inspect_video(URL, engine="gemini")
    key = original.inspect_video(URL, **PLAN)["analysis_key"]
    saved = original.inspect_video(analysis_key=key, segment_index=1)
    new = boot(new_context)
    # Even identical bytes do not make a new selector the owner of the previous plan.
    assert new.inspect_video(URL, **PLAN)["analysis_key"] != key
    assert new.inspect_video(URL, engine="gemini")["cache_key"] != report["cache_key"]
    assert new.inspect_video(URL, engine="gemini")["cache_hit"]
    assert new.inspect_video(analysis_key=key, segment_index=1)["cache_key"] == saved["cache_key"]
    failure = new.inspect_video(analysis_key=key, segment_index=2)
    assert failure["error"]["error_code"] == "MEDIA_DELIVERY_FAILED"
    assert len(runner.commands) == 2 and len(calls) == 3
    assert boot("test-first").inspect_video(URL, engine="gemini")["cache_hit"]
    for path in base.settings.cache_dir.rglob("*.json"):
        assert "test-first" not in path.read_text("utf8") and "test-second" not in path.read_text("utf8")


@pytest.mark.parametrize("native", [False, True])
def test_retry_after_eviction_uses_one_new_copy(setup_public, native):
    base, _, runner, calls, _ = setup_public
    runner.name, runner.audio = "silent", "none"
    service = VideoMCPService(replace(base.settings, public_bv_cache=native), runner=runner,
                              gemini_caller=report_caller(calls))

    def request():
        if native:
            return native_delivery.NativeDelivery(service, "default").prepare(uf.parse_source(URL), None, None)["status"]
        return service.inspect_video(URL, **PLAN)["analysis_key"]

    first = request()
    runner.info.update(acodec="aac")
    assert service.probe_video(URL)["has_audio"]
    uf.media_target(service.settings, URL).cached_path(frames_only=True).unlink()
    runner.info.update(acodec="none", formats=[{"acodec": "none"}])
    assert request() == first == request()
    assert len(runner.commands) == runner.probes == 2 and not calls


def test_replaced_media_retains_both_reports(setup_public):
    service, _, runner, calls, _ = setup_public
    runner.name, runner.audio = "silent", "none"
    first = service.inspect_video(URL, engine="gemini")["cache_key"]
    original = service.cache.report_json_path(first).read_bytes()
    runner.name, runner.audio = "av", "aac"
    runner.info.update(acodec="aac")
    service.probe_video(URL)
    service.inspect_video(URL, engine="gemini", focus="repair")
    second = service.inspect_video(URL, engine="gemini")["cache_key"]
    assert first != second
    assert service.inspect_video(URL, engine="gemini")["cache_key"] == second
    assert service.read_timeline_chunk(first)["cache_key"] == first
    assert service.cache.report_json_path(first).read_bytes() == original
    assert len(runner.commands) == 2 and len(calls) == 3


def test_paid_concurrent_generation_during_client_setup_stops_before_upload(setup_public, monkeypatch):
    from datetime import date

    base, _, runner, _, _ = setup_public
    service = VideoMCPService(base.settings, runner=runner)
    policy = dict(paid_enabled=True, daily_usd=1, monthly_usd=2)
    service.update_gemini_policy(policy)
    peer = Usage(service.settings.cache_dir, paid_authorized=True)
    steps = []

    def client(profile):
        peer.begin(date.today().isoformat(), "paid", "another-call", policy)

        def upload(**kw):
            steps.append("upload")
            return SimpleNamespace(state="ACTIVE", name="temp", mime_type="video/mp4", uri="https://offline.invalid/media")
        return SimpleNamespace(files=SimpleNamespace(upload=upload, delete=lambda **kw: steps.append("delete")))

    monkeypatch.setattr(gemini_profiles, "client_for", client)
    with pytest.raises(gemini_profiles.ProfileError, match="pending"):
        service.inspect_video(URL, engine="gemini", api_profile="paid", paid_authorized=True)
    assert not steps
    assert peer.summary()["daily"][0]["requests"] == 1


def test_revision_remains_current_without_the_earlier_report(setup_public):
    service, _, runner, calls, redirect = setup_public
    runner.name, runner.audio = "silent", "none"
    first = service.inspect_video(URL, engine="gemini")["cache_key"]
    runner.name, runner.audio = "av", "aac"
    runner.info.update(acodec="aac")
    service.probe_video(URL)
    current = service.inspect_video(URL, engine="gemini")["cache_key"]
    assert current != first
    service.cache.report_json_path(first).unlink()
    redirect.reset_mock()
    result = service.inspect_video(URL, engine="gemini")
    assert result["cache_hit"] and result["cache_key"] == current
    assert len(calls) == 2
    redirect.assert_not_called()


@pytest.mark.parametrize("via", ["plan", "native"])
def test_caption_only_result_follows_known_copy_without_fetching_video(setup_public, via):
    base, _, runner, calls, _ = setup_public
    text = "FIRST_CAPTION"

    def fetch(args):
        if "--skip-download" in args and "-o" in args:
            out = Path(args[args.index("-o") + 1])
            out.with_suffix(".en.srt").write_text(f"1\n00:00:00,000 --> 00:00:02,000\n{text}\n\n", encoding="utf8")
        return runner(args)

    service = VideoMCPService(base.settings, runner=fetch, gemini_caller=report_caller(calls))
    delivery = native_delivery.NativeDelivery(service, "default")

    def select():
        if via == "plan":
            service.inspect_video(URL, **PLAN)
        else:
            delivery.prepare(uf.parse_source(URL), None, None)

    runner.name, runner.audio = "silent", "none"
    select()
    first = service.inspect_video(URL, engine="local", detail="low")
    assert "FIRST_CAPTION" in first["markdown"] and len(runner.commands) == 1
    text = "SECOND_CAPTION"
    runner.name, runner.audio = "av", "aac"
    runner.info.update(acodec="aac")
    service.probe_video(URL)
    select()
    second = service.inspect_video(URL, engine="local", detail="low")
    assert "SECOND_CAPTION" in second["markdown"] and first["cache_key"] != second["cache_key"]
    assert service.inspect_video(URL, engine="local", detail="low")["cache_hit"]
    assert len(runner.commands) == 2 and not calls


def test_silence_from_a_different_part_cannot_clear_a_conflict(setup_public):
    service, delivery, runner, _, _ = setup_public
    runner.name, runner.audio = "silent", "none"
    runner.info.update(acodec="aac")
    service.probe_video(URL)
    runner.info.update(id=uf.parse_source(URL).bv + "_p2", acodec="none", formats=[{"acodec": "none"}])
    with pytest.raises(uf.DeliveryError):
        delivery.prepare(uf.parse_source(URL), None, None)
    assert not delivery._tickets and len(runner.commands) == 1
    runner.info.update(id=uf.parse_source(URL).bv)
    assert delivery.prepare(uf.parse_source(URL), None, None)["status"] == "media_ready"


def test_private_downloader_error_keeps_selector_out_of_diagnostics(setup_public, capsys):
    base, _, runner, calls, _ = setup_public
    selector = "cookies-fixture-profile"
    settings = replace(base.settings, public_bv_cache=False, ytdlp_cookies_from_browser=selector)
    service = VideoMCPService(settings, runner=runner, gemini_caller=report_caller(calls))
    runner.fail = "HTTP 403 Forbidden while reading browser " + selector
    with pytest.raises(uf.MediaHTTPForbidden):
        service.inspect_video(URL, **PLAN)
    assert selector not in capsys.readouterr().err and not calls


@pytest.mark.parametrize("native", [True, False])
def test_analysis_publishes_one_proof_and_reuses_it(setup_public, native, monkeypatch):
    import json
    from unittest.mock import Mock

    service, _, runner, _, _ = setup_public
    service = VideoMCPService(replace(service.settings, public_bv_cache=native), runner=runner)
    save = Mock(wraps=uf.atomic_json)
    monkeypatch.setattr(uf, "atomic_json", save)
    plan = service.inspect_video(URL, **PLAN)
    target = uf.media_target(service.settings, URL)
    _, video, _ = target.latest()
    proof = video.path.parent / ("video_low.json" if native else "source-tracks.json")
    data = json.loads(proof.read_bytes())
    assert data["content_identity"] == video.identity == uf.media_identity(str(video.path))
    assert data["stamp"] == uf.media_stamp(video.path)
    assert service.inspect_video(URL, **PLAN)["analysis_key"] == plan["analysis_key"]
    assert len(runner.commands) == save.call_count == 1
    assert not list(target.directory.glob(".content*.json"))
    for invalid in (dict(data, content_identity="wrong"), {k: v for k, v in data.items() if k != "content_identity"}):
        proof.write_text(json.dumps(invalid), encoding="utf8")
        with pytest.raises(uf.MediaQualificationError):
            target.latest()


@pytest.mark.parametrize("native,selector,adaptive", [(True, "", False), (False, "test-first", False),
                                                        (False, "", True)])
def test_unbound_url_report_is_not_reused(setup_public, native, selector, adaptive):
    service, _, runner, calls, _ = setup_public
    settings = replace(service.settings, public_bv_cache=native, ytdlp_cookies_from_browser=selector)
    service = VideoMCPService(settings, runner=runner, gemini_caller=report_caller(calls))
    key = service.inspect_video(URL, engine="gemini", adaptive_sampling=adaptive)["cache_key"]
    unbound = service.cache.load(key)
    del unbound.analysis_capture["url_binding"]
    service.cache.save(unbound)
    current = service.inspect_video(URL, engine="gemini", adaptive_sampling=adaptive)
    assert not current["cache_hit"] and current["cache_key"] != key
    assert service.inspect_video(URL, engine="gemini", adaptive_sampling=adaptive)["cache_key"] == current["cache_key"]
    assert service.read_timeline_chunk(key)["cache_key"] == key
    assert len(calls) == 2 and len(runner.commands) == 1


@pytest.mark.parametrize("selector", ["", "test-first"])
@pytest.mark.parametrize("part,wrong", [("", "_p2"), ("?p=2", ""), ("", None)])
def test_private_plan_checks_downloaded_bv_part(setup_public, selector, part, wrong):
    service, _, runner, _, _ = setup_public
    url = URL + part
    source = uf.parse_source(url)

    def download(args):
        result = runner(args)
        if "--ignore-config" in args and "--skip-download" not in args:
            output = "" if wrong is None else source.bv + wrong + "\t" + result.stdout.partition("\t")[2]
            return CompletedProcess(args, 0, output, "")
        return result

    settings = replace(service.settings, public_bv_cache=False, ytdlp_cookies_from_browser=selector)
    mismatched = VideoMCPService(settings, runner=download)
    with pytest.raises(uf.DeliveryError, match="different BV or part"):
        mismatched.inspect_video(url, **PLAN)
    assert uf.media_target(settings, url).cached_path() is None
    assert VideoMCPService(settings, runner=runner).inspect_video(url, **PLAN)["analysis_key"]
    assert len(runner.commands) == 2

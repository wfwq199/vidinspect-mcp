"""Real FFmpeg media, offline downloader and loopback-only networking."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from subprocess import CompletedProcess, run
import asyncio
import json
import os
import shutil
from threading import Event
from unittest.mock import Mock
from urllib.parse import urlsplit

import httpx
import pytest

from test_chat_routes import BV, URL, invoke
from test_p0_p1 import fixture, report_caller
from video_mcp import url_fetcher as uf
from video_mcp.cache import build_cache_key, operation_lock
from video_mcp.http_app import VideoHttpASGIApp
from video_mcp.media import default_command_runner
from video_mcp.native_delivery import NativeDelivery
from video_mcp.server import build_mcp_server
from video_mcp.service import VideoMCPService
from video_mcp.tool_diagnostics import DeliveryError, OperationInProgress


def pinned_file(root, url, plan):
    _, directory = uf._bound_location(root, url, plan)
    return uf.completed_media(directory)


@pytest.fixture(scope="module")
def clips(tmp_path_factory):
    root = tmp_path_factory.mktemp("clips")
    samples = {}
    for name, codec in [("av", "libx264"), ("silent", "libx264"), ("unsupported", "mpeg4")]:
        path = root / (name + ".mp4")
        audio = [] if name == "silent" else ["-f", "lavfi", "-i", "sine=frequency=410:sample_rate=24000"]
        run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "testsrc2=size=160x96:rate=10", *audio,
             "-t", "6", "-c:v", codec, "-c:a", "aac", str(path)], check=True)
        samples[name] = path
    samples["broken"] = root / "broken.mp4"
    samples["broken"].write_bytes(b"not a movie")
    samples["wrong_container"] = root / "wrong_container.mkv"
    run(["ffmpeg", "-loglevel", "error", "-i", str(samples["av"]), "-c", "copy",
         str(samples["wrong_container"])], check=True)
    return samples


class Downloader:
    def __init__(self, clips):
        self.clips = clips
        self.name = "av"
        self.audio = "mp4a.40.2"
        self.commands = []
        self.probes = 0
        self.info = {"duration": 6, "title": "offline"}
        self.fail = ""
        self.gate = None

    def __call__(self, args):
        if args[0] != "yt-dlp":
            if args[0] == "ffprobe":
                self.probes += 1
            return default_command_runner(args)
        if "--skip-download" in args:
            return CompletedProcess(args, 0, json.dumps(self.info), "")
        self.commands.append(args)
        assert args[args.index("--proxy") + 1].startswith("http://127.0.0.1:")
        if self.gate:
            self.gate[0].set()
            assert self.gate[1].wait(10)
        src = uf.parse_source(args[-1])
        p = urlsplit(src.public_id).query.removeprefix("p=")
        source_id = src.bv + ("_p" + p if p else "")
        shutil.copyfile(self.clips[self.name], args[args.index("-o")+1])
        stdout = source_id + "\t" + json.dumps([{"acodec": self.audio}])
        return CompletedProcess(args, int(bool(self.fail)), stdout, self.fail)


@pytest.fixture
def setup_public(tmp_path, monkeypatch, public_media_dns, clips):
    calls = []
    caller = report_caller(calls)
    svc, _, _ = fixture(tmp_path, caller, monkeypatch)
    runner = Downloader(clips)
    svc = VideoMCPService(replace(svc.settings, public_bv_cache=True, public_base_url="https://chat.test",
                                  allow_local_files=False, expose_host_paths=False), runner=runner, gemini_caller=caller)
    redirect = Mock(side_effect=lambda url: url)
    monkeypatch.setattr(uf, "validate_outbound_redirects", redirect)
    monkeypatch.setattr("video_mcp.service.validate_outbound_redirects", redirect)
    monkeypatch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", 20)
    return svc, NativeDelivery(svc, "default"), runner, calls, redirect


@pytest.mark.parametrize("failure", ["identity", "empty", "write", "replace", "after_move"])
def test_commit_recovery(setup_public, monkeypatch, failure):
    svc, delivery, runner, _, _ = setup_public
    src = uf.parse_source(BV)
    publish = uf.publish_file
    def abort_after_move(*args):
        publish(*args)
        raise OSError("interrupted commit")

    with monkeypatch.context() as patch:
        if failure == "after_move":
            patch.setattr(uf, "publish_file", abort_after_move)
        elif failure == "identity":
            patch.setattr(uf, "media_stamp", Mock(side_effect=OSError("no stamp")))
        elif failure == "empty":
            patch.setattr(uf, "media_stamp", Mock(return_value=None))
        elif failure == "write":
            patch.setattr(uf, "atomic_json", Mock(side_effect=OSError("no space")))
        else:
            replace_file = Path.replace
            def fail_json(self, target):
                if str(target).endswith(".json"):
                    raise OSError("metadata rename")
                return replace_file(self, target)
            patch.setattr(Path, "replace", fail_json)
        with pytest.raises((OSError, DeliveryError)):
            delivery.prepare(src, 0, None)
        assert not delivery._tickets
    restarted = NativeDelivery(VideoMCPService(svc.settings, runner=runner), "default")
    assert restarted.prepare(src, 0, None)["status"] == "media_ready"
    count = len(runner.commands)
    assert restarted.prepare(src, 0, None)["status"] == "media_ready"
    assert len(runner.commands) == count
    if failure == "after_move":
        assert count == 1


@pytest.mark.parametrize("operation", ["local", "gemini", "plan", "zoom"])
def test_analysis_only_media(setup_public, operation):
    svc, delivery, runner, calls, _ = setup_public
    runner.name = "unsupported"  # Decodable MPEG-4 Part 2 + AAC, ineligible for direct delivery.
    app = build_mcp_server(svc, delivery=delivery)
    if operation == "zoom":
        frame = invoke(app, "zoom_in_frames", source=BV, start_time="3", end_time="3", count=1,
                       as_grid=False, pad_sec=0)
        assert "3.0" in str(frame), frame
    elif operation == "plan":
        plan = invoke(app, source=BV, engine="gemini", adaptive_sampling=True, segment_duration_sec=4)
        assert len(plan.get("windows", [])) == 2, plan
    else:
        row = invoke(app, source=BV, engine=operation)
        assert row["status"] == "completed" and row["result_status"] == "saved", row
        if operation == "local":
            assert row["audio_analysis"] == "analyzed"
    assert len(runner.commands) == runner.probes == 1
    assert not delivery._tickets
    if operation == "plan":
        disabled = VideoMCPService(replace(svc.settings, public_bv_cache=False), runner=runner,
                                   gemini_caller=report_caller(calls))
        assert disabled.inspect_video(analysis_key=plan["analysis_key"], segment_index=1)["cache_key"]
        assert len(calls) == len(runner.commands) == 1
    assert invoke(app, source=BV)["stage"] == "media_delivery"
    assert not delivery._tickets


@pytest.mark.parametrize("slot", ["verified", "analysis"])
@pytest.mark.parametrize("orphan", ["proof", "empty"])
def test_recover_missing_media_under_lock(setup_public, slot, orphan):
    svc, delivery, runner, _, _ = setup_public
    src = uf.parse_source(BV)
    if slot == "verified":
        original = delivery.prepare(src, 0, None)["media_url"]
    else:
        runner.name = "unsupported"
        uf.analysis_video(svc.settings, URL, runner)
    slot_dir = uf.public_directory(svc.settings.cache_dir, src) / slot
    path = uf.completed_media(slot_dir)
    path.unlink()
    if orphan == "empty":
        path.with_suffix(".json").unlink()

    # A non-owning lookup must not change the cache, even if only the proof remains.
    assert uf.media_target(svc.settings, URL).cached_path() is None
    assert slot_dir.is_dir() and path.with_suffix(".json").exists() == (orphan == "proof")
    restarted = NativeDelivery(VideoMCPService(svc.settings, runner=runner), "default")

    def retrieve():
        if slot == "verified":
            return restarted.prepare(src, 0, None)["media_url"]
        return uf.analysis_video(svc.settings, URL, runner)[0]

    entered, release = runner.gate = Event(), Event()
    with ThreadPoolExecutor(3) as pool:
        jobs = [pool.submit(retrieve) for _ in range(3)]
        assert entered.wait(5)
        release.set()
        results = [job.result() for job in jobs]
    results.append(retrieve())
    assert len(runner.commands) == 2
    current = uf.media_target(svc.settings, URL).cached_path()
    assert current.read_bytes() == runner.clips[runner.name].read_bytes()
    assert len(list(slot_dir.parent.rglob("video_low.mp4"))) == 1
    if slot == "analysis":
        assert set(results) == {current} and not restarted._tickets
    else:
        async def read(owner, link):
            app = VideoHttpASGIApp(None, delivery=owner, allowed_hosts=["chat.test"])
            async with httpx.AsyncClient(transport=httpx.ASGITransport(app)) as client:
                return (await client.get(link)).status_code
        assert asyncio.run(read(delivery, original)) == 404
        assert asyncio.run(read(restarted, results[-1])) == 200


@pytest.mark.parametrize("bad", ["unexpected", "invalid", "foreign", "denied", "busy", "empty_media"])
def test_uncertain_slot_preserved_through_recovery(setup_public, monkeypatch, bad):
    svc, delivery, runner, _, _ = setup_public
    src = uf.parse_source(BV)
    delivery.prepare(src, 0, None)
    slot = uf.public_directory(svc.settings.cache_dir, src) / "verified"
    path = uf.completed_media(slot)
    proof = path.with_suffix(".json")
    path.unlink()
    if bad == "unexpected":
        (slot / "another.file").write_bytes(b"preserve")
    elif bad == "invalid":
        proof.write_bytes(b"{")
    elif bad == "foreign":
        uf.atomic_json(proof, {**json.loads(proof.read_bytes()), "extra": "preserve"})
    elif bad == "empty_media":
        path.touch()
    elif bad == "denied":
        monkeypatch.setattr(uf, "read_media_bytes", Mock(side_effect=PermissionError("private-path")))
    elif bad == "busy":
        monkeypatch.setattr(uf, "publish_file", Mock(side_effect=uf.MediaCacheAccessDenied("rename")))
    before = {f.name: f.read_bytes() for f in slot.iterdir()}
    with pytest.raises((DeliveryError, uf.MediaCacheAccessDenied)) as err:
        delivery.prepare(src, 0, None)
    assert "private-path" not in str(err.value)
    assert {f.name: f.read_bytes() for f in slot.iterdir()} == before
    assert len(runner.commands) == 1 + (bad == "busy") and len(delivery._tickets) == 1


@pytest.mark.skipif(os.name != "nt", reason="Windows exclusive file handle")
def test_busy_orphan_on_disk_is_preserved_before_download(setup_public):
    import win32con
    import win32file
    svc, delivery, runner, _, _ = setup_public
    src = uf.parse_source(BV)
    delivery.prepare(src, 0, None)
    path = uf.completed_media(uf.public_directory(svc.settings.cache_dir, src) / "verified")
    path.unlink()
    proof = path.with_suffix(".json")
    original = proof.read_bytes()
    handle = win32file.CreateFile(str(proof), win32con.GENERIC_READ, 0, None, win32con.OPEN_EXISTING, 0, None)
    try:
        with pytest.raises(uf.MediaCacheAccessDenied) as error:
            delivery.prepare(src, 0, None)
        assert error.value.busy and len(runner.commands) == 1
    finally:
        handle.Close()
    assert proof.read_bytes() == original
    assert delivery.prepare(src, 0, None)["status"] == "media_ready"
    assert len(runner.commands) == 2


def test_analysis_copy_cannot_be_promoted_by_directory_rename(setup_public):
    svc, delivery, runner, _, _ = setup_public
    runner.name = "unsupported"
    path, _ = uf.analysis_video(svc.settings, URL, runner)
    path.parent.rename(path.parent.with_name("verified"))
    with pytest.raises(DeliveryError):
        delivery.prepare(uf.parse_source(BV), 0, None)
    assert not delivery._tickets and len(runner.commands) == 1


def test_local_incomplete_outline_retries(setup_public):
    svc, delivery, runner, _, _ = setup_public
    app = build_mcp_server(svc, delivery=delivery)
    runner.fail = "HTTP Error 403: Forbidden"
    outline = invoke(app, source=BV, engine="local")
    assert outline["result_status"] == "partial" and outline["audio_analysis"] == "not_analyzed"
    assert "No sharp WAV" not in str(outline)
    assert not invoke(app, "probe_video", source=BV, history_only=True)["cached_reports"]
    runner.fail = ""
    recovered = invoke(app, source=BV, engine="local")
    assert not recovered["cache_hit"] and recovered["audio_analysis"] == "analyzed"
    assert invoke(app, source=BV, engine="local")["cache_hit"] and len(runner.commands) == 2
    assert invoke(app, source=BV)["status"] == "media_ready" and len(runner.commands) == 2


def test_unavailable_local_probe_is_not_confirmed_silence(setup_public, tmp_path):
    base, _, runner, _, _ = setup_public
    file = tmp_path / "sample.mp4"
    file.write_bytes(b"unreadable sample")
    svc = VideoMCPService(replace(base.settings, allow_local_files=True, allowed_media_dirs=(tmp_path,)),
                          runner=runner)
    for hit in (False, True):
        row = svc.inspect_video(str(file), engine="local", detail="low")
        assert row["cache_hit"] == hit and row["audio_analysis"] == "not_analyzed"
    partial = svc.inspect_video(str(file), engine="local", detail="balanced")
    assert partial["result_status"] == "partial" and partial["audio_analysis"] == "not_analyzed"
    assert "cache_key" not in partial


@pytest.mark.parametrize("warm", [False, True])
def test_silent_source_cold_warm_and_restart(setup_public, monkeypatch, warm):
    svc, delivery, runner, calls, _ = setup_public
    runner.name, runner.audio = "silent", "none"
    runner.info.update(width=160, height=96, acodec="none")
    if warm:
        assert delivery.prepare(uf.parse_source(BV), 0, None)["status"] == "media_ready"
        # Fresh Tier-1 metadata need not repeat the earlier source track inventory.
        runner.info.pop("acodec")
    wav = Mock(side_effect=AssertionError("Silent material has no audio to extract."))
    monkeypatch.setattr("video_mcp.engines.extract_audio_wav", wav)
    settings = svc.settings
    for refresh in [False, True]:
        new = VideoMCPService(settings, runner=runner)
        app = build_mcp_server(new, delivery=NativeDelivery(new, "default"))
        saved = invoke(app, source=BV, engine="local", force_refresh=refresh)
        assert saved["result_status"] == "saved" and saved["audio_analysis"] == "no_audio"
        assert not saved["cache_hit"]
        hit = invoke(app, source=BV, engine="local")
        assert hit["cache_hit"] and hit["audio_analysis"] == "no_audio"
    assert not wav.called and not calls
    assert len(runner.commands) == runner.probes == 1


@pytest.mark.parametrize("dimensions", [False, True])
def test_off_declared_track_must_be_present_before_caching(setup_public, dimensions):
    base, _, runner, calls, _ = setup_public
    runner.name = "silent"
    runner.info.update(acodec="mp4a.40.2")
    if dimensions:
        runner.info.update(width=160, height=96)
    svc = VideoMCPService(replace(base.settings, public_bv_cache=False), runner=runner)
    app = build_mcp_server(svc)
    outline = invoke(app, source=URL, engine="local")
    assert outline["result_status"] == "partial" and outline["audio_analysis"] == "not_analyzed"
    assert "cache_key" not in outline
    runner.name = "av"
    fresh = invoke(app, source=URL, engine="local")
    assert fresh["result_status"] == "saved" and fresh["audio_analysis"] == "analyzed"
    assert invoke(app, source=URL, engine="local")["cache_hit"]
    assert len(runner.commands) == 2 and not calls


@pytest.mark.parametrize("declared,actual,expected", [
    ("none", "silent", "no_audio"), ("none", "av", "analyzed"), ("", "silent", "not_analyzed"),
])
def test_off_checks_stored_file_against_source_audio(setup_public, declared, actual, expected):
    base, _, runner, _, _ = setup_public
    runner.name, runner.audio = actual, declared or None
    runner.info.update(width=160, height=96, acodec=declared)
    svc = VideoMCPService(replace(base.settings, public_bv_cache=False), runner=runner)
    row = svc.inspect_video(URL, engine="local")
    assert row["audio_analysis"] == expected
    assert (row["result_status"] == "partial") == (expected == "not_analyzed")
    assert len(runner.commands) == runner.probes == 1


@pytest.mark.parametrize("cookies", ["", "isolated-test"])
def test_private_track_repair_does_not_move_or_replace_an_existing_copy(setup_public, cookies):
    base, _, runner, calls, _ = setup_public
    runner.info["acodec"] = "mp4a.40.2"
    settings = replace(base.settings, public_bv_cache=bool(cookies), ytdlp_cookies_from_browser=cookies)
    work = uf.shared_media_dir(settings.cache_dir, URL)
    work.mkdir(parents=True)
    old = work / "video_low.mp4"
    shutil.copyfile(runner.clips["silent"], old)
    stamp = uf.media_stamp(old)
    for _ in range(2):
        svc = VideoMCPService(settings, runner=runner)
        row = svc.inspect_video(URL, engine="local", force_refresh=True)
        assert row["result_status"] == "saved" and row["audio_analysis"] == "analyzed"
        assert pinned_file(settings.cache_dir, URL, {"media_scope": ""}) == old
        assert uf.media_stamp(old) == stamp and old.read_bytes() == runner.clips["silent"].read_bytes()
    old.unlink()  # Simulate cleanup of only the old, silent media.
    restarted = VideoMCPService(settings, runner=runner)
    assert restarted.inspect_video(URL, engine="local", force_refresh=True)["audio_analysis"] == "analyzed"
    assert len(runner.commands) == 1 and not calls
    assert ("--cookies-from-browser" in runner.commands[0]) == bool(cookies)
    assert not (settings.cache_dir / "public-bv").exists()


@pytest.mark.parametrize("cookies", ["", "fixture-cookie-parameter"])
@pytest.mark.parametrize("repair_first", ["local", "gemini", "plan"])
def test_new_work_prefers_repaired_copy_but_old_plans_remain_bound(setup_public, monkeypatch, cookies, repair_first):
    from video_mcp.cache import media_identity
    from video_mcp.media import probe_video

    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=bool(cookies), ytdlp_cookies_from_browser=cookies)
    caller = report_caller(calls)
    received = []

    def model(key, model, video, *args, **kwargs):
        received.append((kwargs["profile"].name, video.read_bytes() == runner.clips["av"].read_bytes(),
                         probe_video(video).has_audio))
        return caller(key, model, video, *args, **kwargs)

    def boot():
        service = VideoMCPService(config, runner=runner, gemini_caller=model)
        app = build_mcp_server(service, delivery=NativeDelivery(service, "default") if cookies else None)
        return service, app

    svc, app = boot()
    runner.name, runner.audio = "silent", "none"
    plan = dict(source=URL, engine="gemini", adaptive_sampling=True, segment_duration_sec=3)
    old_key = invoke(app, **plan)["analysis_key"]
    old = svc._load_segment_plan(old_key)
    original = pinned_file(config.cache_dir, URL, old)
    assert not old.get("media_store") and old["media_stamp"] == uf.media_stamp(original)
    assert original.read_bytes() == runner.clips["silent"].read_bytes() and not calls
    runner.name, runner.audio = "av", "mp4a.40.2"
    runner.info["acodec"] = runner.audio
    if repair_first == "plan":
        # Simulate a previously unclassified private copy with no evidence of source silence.
        original.with_name("source-tracks.json").unlink()
        assert invoke(app, **plan, focus="recover")["analysis_key"] != old_key
    else:
        assert invoke(app, source=URL, engine=repair_first, focus="recover")["result_status"] == "saved"
    repaired = original.parent / "with-audio/video_low.mp4"
    assert repaired.read_bytes() == runner.clips["av"].read_bytes()
    assert uf.media_stamp(original) == old["media_stamp"]
    assert len(runner.commands) == 2
    svc, app = boot()
    svc.update_gemini_policy({"paid_enabled": True, "daily_usd": 1, "monthly_usd": 2})
    assert invoke(app, source=URL, engine="gemini", api_profile="paid")["error_code"] == "PAID_AUTHORIZATION_REQUIRED"
    for profile in ("free", "paid"):
        request = dict(source=URL, engine="gemini", api_profile=profile, paid_authorized=profile == "paid")
        assert invoke(app, **request)["result_status"] == "saved"
        assert invoke(app, **request)["cache_hit"]
    assert received[-2:] == [("free", True, True), ("paid", True, True)]
    assert all(exact for _, exact, _ in received)
    assert len(received) == 2 + (repair_first == "gemini")
    new_key = invoke(app, **plan)["analysis_key"]
    new = svc._load_segment_plan(new_key)
    assert new_key != old_key and new["media_store"] == "with-audio"
    assert pinned_file(config.cache_dir, URL, new) == repaired
    assert new["media_stamp"] == uf.media_stamp(repaired)
    assert new["content_identity"] == media_identity(str(repaired)) != old["content_identity"]
    assert pinned_file(config.cache_dir, URL, old) == original
    svc, app = boot()
    previously = len(received)
    refused = invoke(app, analysis_key=old_key, segment_index=1)
    assert refused.get("error", refused)["error_code"] == "MEDIA_DELIVERY_FAILED"
    assert len(received) == previously
    assert not svc.cache.report_json_path(svc._window_key(old_key, 1)).exists()
    win = dict(analysis_key=new_key, segment_index=1)
    assert "cache_key" in invoke(app, **win) and received[-1][2]
    with monkeypatch.context() as patch:
        submit = Mock(side_effect=AssertionError("saved window resubmitted"))
        patch.setattr(svc.analysis_tasks, "submit", submit)
        assert invoke(app, **win)["cache_hit"] and not submit.called
    original.unlink()
    svc, app = boot()
    failed = invoke(app, analysis_key=old_key, segment_index=2)
    assert failed.get("error", failed)["error_code"] == "PLAN_PARAMETER_MISMATCH"
    assert invoke(app, analysis_key=new_key, segment_index=2)["cache_key"] and received[-1][2]
    assert invoke(app, source=URL, engine="gemini", focus="after-cleanup")["result_status"] == "saved"
    assert received[-1] == ("free", True, True)
    assert invoke(app, "zoom_in_frames", source=URL, start_time="1", end_time="1", count=1, as_grid=False)
    assert len(runner.commands) == 2 and not (config.cache_dir / "public-bv").exists()
    assert all(("--cookies-from-browser" in cmd) == bool(cookies) for cmd in runner.commands)
    svc.update_gemini_policy({"free_enabled": False})
    denied = invoke(app, analysis_key=new_key, segment_index=1)
    assert denied.get("error", denied)["error_code"] == "PROFILE_POLICY_DENIED"


@pytest.mark.parametrize("first", ["local", "gemini", "plan", "frames"])
@pytest.mark.parametrize("cookies", ["", "synthetic"])
def test_missing_private_audio_is_visual_only_until_recovered(setup_public, cookies, first):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=bool(cookies), ytdlp_cookies_from_browser=cookies)
    runner.name = "silent"
    runner.info["acodec"] = "mp4a.40.2"

    def restart():
        svc = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
        return build_mcp_server(svc, delivery=NativeDelivery(svc, "default") if cookies else None)

    app = restart()
    plan = dict(source=URL, engine="gemini", adaptive_sampling=True, segment_duration_sec=3)
    if first == "local":
        partial = invoke(app, source=URL, engine="local")
        assert partial["result_status"] == "partial" and partial["audio_analysis"] == "not_analyzed"
    elif first != "frames":
        failed = invoke(app, **plan) if first == "plan" else invoke(app, source=URL, engine="gemini")
        assert failed.get("error", failed)["error_code"] == "MEDIA_DELIVERY_FAILED"
    assert "2.0" in str(invoke(app, "zoom_in_frames", source=URL, start_time="2", end_time="2",
                               count=1, as_grid=False, pad_sec=0))
    assert len(runner.commands) == 1
    runner.info.pop("acodec")
    app = restart()
    for options in (plan, dict(source=URL, engine="gemini")):
        failed = invoke(app, **options)
        assert failed.get("error", failed)["error_code"] == "MEDIA_DELIVERY_FAILED"
        assert "silence was not confirmed" in str(failed)
    assert not calls and not list(config.cache_dir.rglob("segment-plan.json"))
    assert not list(config.cache_dir.rglob("report.json")) and len(runner.commands) == 3
    assert len(list(config.cache_dir.rglob("video_low.mp4"))) == 1
    runner.name = "av"
    assert invoke(app, **plan)["analysis_key"]
    assert invoke(app, source=URL, engine="gemini")["result_status"] == "saved"
    assert len(runner.commands) == 4 and len(calls) == 1


@pytest.mark.parametrize("first", ["local", "frames", "plan"])
def test_private_silence_survives_restart_only_for_same_media(setup_public, first):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=False)
    runner.name, runner.audio = "silent", "none"
    runner.info["acodec"] = "none"

    def app():
        return build_mcp_server(VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls)))

    plan = dict(source=URL, engine="gemini", adaptive_sampling=True, segment_duration_sec=3)
    if first == "frames":
        assert "1.0" in str(invoke(app(), "zoom_in_frames", source=URL, start_time="1", end_time="1",
                                   count=1, as_grid=False, pad_sec=0))
    elif first == "local":
        assert invoke(app(), source=URL, engine="local")["audio_analysis"] == "no_audio"
    else:
        assert invoke(app(), **plan)["analysis_key"]
    runner.info.pop("acodec")
    assert invoke(app(), **plan, focus="restart")["analysis_key"]
    assert invoke(app(), source=URL, engine="local", force_refresh=True)["audio_analysis"] == "no_audio"
    assert not calls and len(runner.commands) == 1
    original = uf.shared_media_dir(config.cache_dir, URL) / "video_low.mp4"
    replacement = original.with_suffix(".replacement")
    shutil.copyfile(runner.clips["silent"], replacement)
    previous = uf.media_stamp(original)
    replacement.replace(original)
    assert previous != uf.media_stamp(original)
    runner.audio = "mp4a.40.2"
    failed = invoke(app(), **plan, focus="unconfirmed")
    assert failed.get("error", failed)["error_code"] == "MEDIA_DELIVERY_FAILED"
    assert len(runner.commands) == 2 and not calls


@pytest.mark.parametrize("tracks,download_codec", [
    (None, "mp4a.40.2"),
    ([{"acodec": "none"}, {"acodec": "mp4a.40.2"}], "mp4a.40.2"),
    ([{}, {"acodec": "none"}], None),
])
def test_selected_video_only_format_does_not_prove_silence(setup_public, tracks, download_codec):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=False)
    runner.name = "silent"
    runner.info.update(acodec="none", formats=tracks)
    runner.audio = download_codec

    def ask():
        svc = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
        return invoke(build_mcp_server(svc), source=BV, engine="gemini")

    for _ in range(2):
        failed = ask()
        assert failed.get("error", failed)["error_code"] == "MEDIA_DELIVERY_FAILED"
    proof, = config.cache_dir.rglob("source-tracks.json")
    assert not calls and json.loads(proof.read_bytes())["tracks"] == ("missing" if download_codec else "unknown")
    runner.name = "av"
    assert ask()["result_status"] == "saved" and ask()["cache_hit"]
    assert len(calls) == 1 and len(runner.commands) == 3


def test_changed_audio_declaration_invalidates_previous_silence_even_if_repair_fails(setup_public):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=False)
    work = uf.shared_media_dir(config.cache_dir, URL)
    runner.name, runner.audio = "silent", "none"
    runner.info.update(acodec="none", formats=[{"acodec": "none"}])
    svc = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
    assert svc.inspect_video(URL, engine="local")["audio_analysis"] == "no_audio"
    plan = dict(engine="gemini", staged_segments=True, adaptive_sampling=True, segment_duration_sec=3)
    assert len(runner.commands) == 1 and len(list(work.rglob("video_low.mp4"))) == 1
    assert svc.inspect_video(URL, **plan)["analysis_key"] and len(runner.commands) == 1
    runner.info["acodec"] = runner.audio = "mp4a.40.2"
    assert svc.inspect_video(URL, engine="local", force_refresh=True)["result_status"] == "partial"
    svc = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
    with pytest.raises(uf.MissingAudioTrack):
        svc.inspect_video(URL, **plan, focus="fresh")
    assert len(runner.commands) == 3 and not calls


@pytest.mark.parametrize("orphan", [False, True])
def test_native_first_missing_track_retains_only_frames(setup_public, orphan):
    svc, delivery, runner, calls, _ = setup_public
    runner.name = "silent"
    app = build_mcp_server(svc, delivery=delivery)
    if orphan:
        assert invoke(app, source=BV)["error_code"] == "MEDIA_DELIVERY_FAILED"
        frame_path = uf.public_directory(svc.settings.cache_dir, uf.parse_source(BV)) / "frames/video_low.mp4"
        frame_path.unlink()
    failed = invoke(app, source=BV)
    assert failed["error_code"] == "MEDIA_DELIVERY_FAILED"
    assert not delivery._tickets and not calls
    assert "2.0" in str(invoke(app, "zoom_in_frames", source=BV, start_time="2", end_time="2",
                               count=1, as_grid=False, pad_sec=0))
    assert len(runner.commands) == 1 + orphan
    runner.name = "av"
    assert invoke(app, source=BV)["status"] == "media_ready"
    assert len(runner.commands) == 2 + orphan and len(delivery._tickets) == 1 and not calls


@pytest.mark.parametrize("recover", ["av", "unsupported", "native"])
def test_missing_track_keeps_frames_and_cannot_poison_reports(setup_public, recover):
    svc, delivery, runner, calls, _ = setup_public
    runner.name = "silent"
    runner.info.update(width=160, height=96, acodec="mp4a.40.2")
    app = build_mcp_server(svc, delivery=delivery)
    result = invoke(app, source=BV, engine="local")
    assert result["result_status"] == "partial" and result["audio_analysis"] == "not_analyzed"
    assert "silence was not confirmed" in str(result["warnings"])
    assert not invoke(app, "probe_video", source=BV, history_only=True)["cached_reports"]
    assert not delivery._tickets and "cache_key" not in result
    new = VideoMCPService(svc.settings, runner=runner)
    restarted = NativeDelivery(new, "default")
    app = build_mcp_server(new, delivery=restarted)
    assert "3.0" in str(invoke(app, "zoom_in_frames", source=BV, start_time="3", end_time="3",
                                count=1, as_grid=False, pad_sec=0))
    assert len(runner.commands) == 1 and not restarted._tickets
    runner.name = "av" if recover == "native" else recover
    if recover == "native":
        assert invoke(app, source=BV)["status"] == "media_ready"
    saved = invoke(app, source=BV, engine="local")
    assert not saved["cache_hit"] and saved["audio_analysis"] == "analyzed"
    assert saved["result_status"] == "saved"
    assert invoke(app, source=BV, engine="local")["cache_hit"]
    assert len(runner.commands) == 2 and len(restarted._tickets) == int(recover == "native") and not calls


def test_missing_track_does_not_start_a_model_or_sign_an_incomplete_copy(setup_public):
    svc, delivery, runner, calls, _ = setup_public
    runner.name = "silent"
    app = build_mcp_server(svc, delivery=delivery)
    for engine in ("gemini", "chatgpt"):
        failed = invoke(app, source=BV, engine=engine)
        assert "MEDIA_DELIVERY_FAILED" in str(failed), failed
    assert len(runner.commands) == 2 and not delivery._tickets and not calls
    assert not invoke(app, "probe_video", source=BV, history_only=True)["cached_reports"]


@pytest.mark.parametrize("enabled", [False, True])
def test_partial_outline_sync_background_and_failed_refresh(setup_public, monkeypatch, enabled):
    base, _, runner, calls, _ = setup_public
    settings = replace(base.settings, public_bv_cache=enabled, oauth_passcode="synthetic-hidden",
                       inline_char_limit=256)
    svc = VideoMCPService(settings, runner=runner)
    delivery = NativeDelivery(svc, "default") if enabled else None
    app = build_mcp_server(svc, delivery=delivery)
    request = dict(source=URL, engine="local")

    def assert_partial(row):
        assert row["status"] == "completed" and row["result_status"] == "partial"
        assert row["audio_analysis"] == "not_analyzed" and not row["cache_hit"]
        assert row["engine_used"].startswith("local") and row["warnings"]
        assert "offline" in row["markdown"] and 0 < len(row["markdown"]) <= 256
        assert not {"cache_key", "report_path", "analysis_key"}.intersection(row)
        assert all(s not in str(row) for s in ("Cache Key", "synthetic-hidden", "private-file"))

    runner.fail = "HTTP Error 403: Forbidden private-file"
    sync = invoke(app, **request)
    assert_partial(sync)
    with monkeypatch.context() as patch:
        patch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", 0)
        receipt = invoke(app, **request)
        assert receipt["status"] in {"queued", "running"}
        task = {"task_id": receipt["task_id"]}
        final = invoke(app, "get_video_analysis_progress", **task)
        assert_partial(final)
        assert all(final[k] == sync[k] for k in ("markdown", "warnings", "audio_analysis", "engine_used"))
        restarted = build_mcp_server(VideoMCPService(settings, runner=runner))
        assert invoke(restarted, "get_video_analysis_progress", **task) == final
    assert not invoke(app, "probe_video", source=URL, history_only=True)["cached_reports"]
    assert len(runner.commands) == 2

    runner.fail = ""
    saved = invoke(app, **request)
    assert saved["result_status"] == "saved" and saved["audio_analysis"] == "analyzed"
    report_path = svc.cache.report_json_path(saved["cache_key"])
    original = report_path.read_bytes()
    with monkeypatch.context() as patch:
        patch.setattr("video_mcp.engines.extract_audio_wav",
                      Mock(side_effect=OSError("synthetic-hidden D:/tmp/private-file")))
        refresh = invoke(app, **request, force_refresh=True)
        assert_partial(refresh)
        assert saved["cache_key"] not in str(refresh)
    assert report_path.read_bytes() == original and invoke(app, **request)["cache_hit"]
    assert len(runner.commands) == 3 and not calls
    assert not delivery or not delivery._tickets


@pytest.mark.parametrize("enabled", [False, True])
@pytest.mark.parametrize("next_suffix", ["", ".zh-Hans.vtt", ".en.srt"])
def test_refresh_subtitles_belong_to_this_attempt(setup_public, monkeypatch, enabled, next_suffix):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=enabled)
    outputs = []

    def download(args):
        if "--skip-download" in args:
            out = Path(args[args.index("-o") + 1])
            marker = "CURRENT_38" if outputs else "OLD_47"
            suffix = next_suffix if outputs else ".en.srt"
            if suffix:
                out.with_suffix(suffix).write_text(
                    f"1\n00:00:00,000 --> 00:00:02,000\n{marker}\n\n", encoding="utf8")
            outputs.append(out.parent)
        return runner(args)

    def boot():
        service = VideoMCPService(config, runner=download, gemini_caller=report_caller(calls))
        return service, build_mcp_server(service, delivery=NativeDelivery(service, "default") if enabled else None)

    svc, app = boot()
    args = dict(source=URL, engine="local")
    saved = invoke(app, **args)
    assert "OLD_47" in saved["markdown"]
    path = svc.cache.report_json_path(saved["cache_key"])
    before = path.read_bytes()
    legacy = path.parent / "work/subs.en.srt"
    legacy.write_text("1\n00:00:00,000 --> 00:00:02,000\nLEGACY_67\n\n", encoding="utf8")
    monkeypatch.setattr("video_mcp.engines.extract_audio_wav", Mock(side_effect=OSError("offline")))
    sync = invoke(app, **args, force_refresh=True)
    monkeypatch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", 0)
    task_id = invoke(app, **args, force_refresh=True)["task_id"]
    svc.analysis_tasks.wait_progress(task_id, 10)
    _, restarted = boot()
    for via in (sync, invoke(app, "get_video_analysis_progress", task_id=task_id),
                invoke(restarted, "get_video_analysis_progress", task_id=task_id)):
        assert via["result_status"] == "partial" and "cache_key" not in via
        assert "OLD_47" not in str(via) and "LEGACY_67" not in str(via)
        assert ("CURRENT_38" in via["markdown"]) == bool(next_suffix)
    assert len(set(outputs)) == 3 and not any(p.exists() for p in outputs)
    assert legacy.is_file() and path.read_bytes() == before
    assert len(runner.commands) == 1 and not calls


def test_partial_outline_redacts_and_bounds_task_text(setup_public, monkeypatch):
    base, _, runner, _, _ = setup_public
    settings = replace(base.settings, oauth_passcode="synthetic-hidden", inline_char_limit=None)
    svc = VideoMCPService(settings, runner=runner)
    from video_mcp.engines import fetch_url_metadata_and_subtitles
    from video_mcp.subtitles import SubtitleCue

    def subtitles(*args, **kwargs):
        info = fetch_url_metadata_and_subtitles(*args, **kwargs)
        info.metadata.title = r"offline D:\private-file\cached.mp4"
        info.metadata.duration_sec = 600
        info.subtitle_cues = [SubtitleCue(i, i + 2, f"first line synthetic-hidden {i}") for i in range(0, 600, 2)]
        return info
    monkeypatch.setattr("video_mcp.engines.fetch_url_metadata_and_subtitles", subtitles)
    monkeypatch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", 0)
    runner.fail = "HTTP Error 403: Forbidden"
    app = build_mcp_server(svc)
    task = invoke(app, source=URL, engine="local", detail="balanced")["task_id"]
    receipt = invoke(app, "get_video_analysis_progress", task_id=task)
    assert "first line" in receipt["markdown"] and len(receipt["markdown"]) <= 4096
    status = (svc.analysis_tasks.root / task / "status.json").read_text(encoding="utf-8")
    assert all(s not in status for s in ("synthetic-hidden", "private-file", "Cache Key", "cache_key"))


def test_delivery_ignores_a_loose_file_outside_verified_storage(setup_public):
    svc, delivery, runner, _, _ = setup_public
    source = uf.parse_source(BV)
    directory = uf.public_directory(svc.settings.cache_dir, source)
    directory.mkdir(parents=True)
    path = directory / "video_low.mp4"
    original = runner.clips["av"].read_bytes()
    path.write_bytes(original)
    link = delivery.prepare(source, 0, None)["media_url"]
    key = urlsplit(link).path.split("/")[2]
    media = delivery._tickets[key].media
    assert media.path != path and media.path.parent.name == "verified"
    assert len(runner.commands) == 1
    assert path.read_bytes() == original
    assert media.stamp == uf.media_stamp(media.path)
    assert delivery.prepare(source, 0, None)["media_url"] != link
    assert len(runner.commands) == 1


def test_pending_proof_not_visible_to_waiter(setup_public, monkeypatch):
    svc, delivery, runner, _, _ = setup_public
    source = uf.parse_source(BV)
    original = uf.atomic_json
    inside, release = Event(), Event()
    def pause(path, proof):
        inside.set()
        assert release.wait(10)
        original(path, proof)
    monkeypatch.setattr(uf, "atomic_json", pause)
    with ThreadPoolExecutor(2) as pool:
        first = pool.submit(delivery.prepare, source, 0, None)
        try:
            assert inside.wait(10)
            second = pool.submit(delivery.prepare, source, 0, None)
            assert not uf.media_target(svc.settings, URL).cached_path() and not delivery._tickets
        finally:
            release.set()
        assert first.result()["media_url"] != second.result()["media_url"]
    assert len(runner.commands) == runner.probes == 1


@pytest.mark.parametrize("operation", ["local", "gemini", "plan", "zoom"])
def test_cold_route_and_probe_once(setup_public, monkeypatch, operation):
    from video_mcp import server
    svc, delivery, runner, _, redirect = setup_public
    app = build_mcp_server(svc, delivery=delivery)
    parsed = Mock(wraps=server.parse_source)
    directory = Mock(wraps=uf.public_directory)
    monkeypatch.setattr(server, "parse_source", parsed)
    monkeypatch.setattr(uf, "public_directory", directory)
    if operation == "zoom":
        result = invoke(app, "zoom_in_frames", source=BV, start_time="3", end_time="3", count=1, pad_sec=0)
        assert "3.0" in str(result)
    elif operation == "plan":
        result = invoke(app, source=BV, engine="gemini", adaptive_sampling=True, segment_duration_sec=4)
        assert len(result["windows"]) == 2
    else:
        assert invoke(app, source=BV, engine=operation)["status"] == "completed"
    assert parsed.call_count == directory.call_count == redirect.call_count == 1
    assert len(runner.commands) == runner.probes == 1
    assert invoke(app, source=BV)["status"] == "media_ready"
    assert len(runner.commands) == runner.probes == 1


def test_public_identity_history_and_reuse(setup_public, tmp_path, monkeypatch):
    svc, delivery, runner, calls, redirect = setup_public
    app = build_mcp_server(svc, delivery=delivery)
    submit = Mock(wraps=svc.analysis_tasks.submit)
    monkeypatch.setattr(svc.analysis_tasks, "submit", submit)
    history = Mock(wraps=svc.cache.history)
    monkeypatch.setattr(svc.cache, "history", history)
    variants = [BV, URL, URL + "?spm_id_from=offline", URL + "/", URL + "/"]
    results = [invoke(app, source=source) for source in variants]
    assert all(row.get("status") == "media_ready" for row in results), results
    assert len({row["media_url"] for row in results}) == 5
    assert len(runner.commands) == redirect.call_count == runner.probes == 1
    assert not calls and not submit.called and not history.called
    assert invoke(app, source=URL + "?p=2")["status"] == "media_ready"
    assert len(runner.commands) == 2
    assert all("--cookies-from-browser" not in cmd and uf.PUBLIC_FORMAT in cmd for cmd in runner.commands)
    assert not invoke(app, "probe_video", source=BV, history_only=True)["cached_reports"]
    local = invoke(app, source=BV, engine="local")
    remote = invoke(app, source=BV, engine="gemini")
    assert local["status"] == remote["status"] == "completed" and len(calls) == 1
    assert invoke(app, source=BV, engine="auto")["cache_hit"]
    assert invoke(app, source=BV)["status"] == "media_ready"
    history = invoke(app, "probe_video", source=URL + "/", history_only=True)
    assert len(history["cached_reports"]) == 2
    assert invoke(app, "read_timeline_chunk", cache_key=remote["cache_key"])["summary"].endswith("A red video")
    frame = invoke(app, "zoom_in_frames", source=BV, start_time="3", end_time="3", count=1,
                   as_grid=False, pad_sec=0)
    assert "3.0" in str(frame)
    assert len(runner.commands) == redirect.call_count == 2
    assert build_cache_key(URL, engine="local") != build_cache_key(URL + "/", engine="local")
    assert not (tmp_path / "public-bv" / "runtime_prefs.json").exists()


def test_public_plans_and_recovery(setup_public, monkeypatch):
    svc, delivery, runner, calls, _ = setup_public
    app = build_mcp_server(svc, delivery=delivery)
    plan = invoke(app, source=BV, engine="gemini", adaptive_sampling=True, segment_duration_sec=4)
    key = plan["analysis_key"]
    assert len(plan["windows"]) == 2 and svc._load_segment_plan(key)["media_store"] == "verified"
    assert not calls and len(runner.commands) == 1
    ref = dict(analysis_key=key, segment_index=1)
    assert invoke(app, **ref, engine="chatgpt")["error_code"] == "PLAN_PARAMETER_MISMATCH"
    assert invoke(app, **ref, source=URL + "?p=2")["error_code"] == "PLAN_PARAMETER_MISMATCH"
    assert invoke(app, analysis_key=key)["error_code"] == "SEGMENT_INDEX_INVALID"
    assert invoke(app, segment_index=1)["error_code"] == "PLAN_NOT_FOUND"
    first = invoke(app, **ref)
    assert first["status"] == "completed", first
    assert len(calls) == 1
    monkeypatch.setattr(svc.analysis_tasks, "submit", Mock(side_effect=AssertionError("duplicate submit")))
    assert invoke(app, **ref)["cache_hit"]
    progress = invoke(app, "get_video_analysis_progress", analysis_key=key)
    assert first["cache_key"] in str(progress)
    assert invoke(app, "read_timeline_chunk", cache_key=first["cache_key"])
    disabled = VideoMCPService(replace(svc.settings, public_bv_cache=False, ytdlp_cookies_from_browser="unused"),
                               runner=runner, gemini_caller=report_caller(calls))
    assert disabled.inspect_video(analysis_key=key, segment_index=2)["cache_key"]
    assert len(calls) == 2 and len(runner.commands) == 1


@pytest.mark.parametrize("name,audio,ok", [
    ("av", "mp4a.40.2", True), ("silent", "none", True), ("silent", None, False),
    ("silent", "mp4a.40.2", False), ("broken", "none", False), ("unsupported", "mp4a", False),
    ("wrong_container", "mp4a", False)])
def test_verified_contents(setup_public, name, audio, ok):
    svc, delivery, runner, calls, _ = setup_public
    runner.name, runner.audio = name, audio
    result = invoke(build_mcp_server(svc, delivery=delivery), source=BV)
    if ok:
        assert result["status"] == "media_ready"
        assert ("无声" in result["next_action"]) == (name == "silent")
    else:
        assert result["stage"] == "media_delivery"
        paths = list(svc.settings.cache_dir.rglob("video_low.mp4"))
        if name == "silent":
            assert len(paths) == 1 and paths[0].parent.name == "frames"
            proof = json.loads(paths[0].with_suffix(".json").read_bytes())
            assert proof["tracks"] == ("missing" if audio else "unknown") and proof["slot"] == "frames"
        else:
            assert not paths
        assert not delivery._tickets
    assert not calls and len(runner.commands) == 1


def test_anonymous_never_adopts_old_and_can_reissue(setup_public, tmp_path, monkeypatch):
    svc, delivery, runner, _, _ = setup_public
    old = uf.shared_media_dir(tmp_path, URL)
    old.mkdir(parents=True)
    path = old / "video_low.mp4"
    original = runner.clips["unsupported"].read_bytes()
    path.write_bytes(original)
    svc.settings = replace(svc.settings, ytdlp_cookies_from_browser="unused")
    private, metadata = uf.analysis_video(svc.settings, URL, runner)
    assert private != path and metadata.has_audio and len(runner.commands) == 1
    assert "--cookies-from-browser" in runner.commands[0]
    runner.fail = "HTTP Error 403: Forbidden private-test-value"
    app = build_mcp_server(svc, delivery=delivery)
    denied = invoke(app, source=BV)
    assert denied["error_code"] == "MEDIA_HTTP_403" and "private-test-value" not in str(denied)
    assert not delivery._tickets
    runner.fail = ""
    with monkeypatch.context() as patch:
        patch.setattr(delivery, "_issue", Mock(side_effect=RuntimeError("sensitive-path")))
        error = invoke(app, source=BV)
        assert error["stage"] == "media_delivery" and "sensitive-path" not in str(error)
    assert invoke(app, source=BV)["status"] == "media_ready"
    assert len(runner.commands) == 3 and not any("--cookies-from-browser" in cmd for cmd in runner.commands[1:])
    assert path.read_bytes() == original
    assert next(iter(delivery._tickets.values())).media.path not in (path, private)


def test_concurrent_wait_and_timeout(setup_public, monkeypatch):
    svc, delivery, runner, _, redirect = setup_public
    entered, release = runner.gate = Event(), Event()
    source = uf.parse_source(BV)
    with ThreadPoolExecutor(4) as pool:
        jobs = [pool.submit(delivery.prepare, source, 0, None) for _ in range(4)]
        assert entered.wait(5)
        release.set()
        assert len({job.result()["media_url"] for job in jobs}) == 4
    assert len(runner.commands) == redirect.call_count == 1
    monkeypatch.setattr(uf, "PUBLIC_WAIT_SECONDS", .08)
    other = uf.parse_source(URL + "?p=2")
    with operation_lock(uf.public_directory(svc.settings.cache_dir, other)):
        with pytest.raises(OperationInProgress):
            delivery.prepare(other, 0, None)
    assert len(runner.commands) == 1


def test_redirect_and_identity(setup_public):
    svc, delivery, runner, _, redirect = setup_public
    for dest in [URL + "?p=2", URL + "?token=a", URL.replace(BV, "BV1234567890"), "https://other.test"]:
        redirect.side_effect = lambda _, target=dest: target
        with pytest.raises(DeliveryError):
            delivery.prepare(uf.parse_source(BV), 0, None)
    assert not runner.commands
    assert len({uf.parse_source(u).public_id for u in [URL, URL + "?p=1", URL + "?p=2",
                URL.replace("www.", "m."), URL.replace("www.", ""), URL.replace("https", "http"),
                URL + "#chapter"]}) == 7
    for query in ("?q=x", "?q=x&q=y", "?signature=x", "?p=2&p=2", "?p=%32"):
        assert uf.media_target(svc.settings, URL + query).directory == uf.shared_media_dir(svc.settings.cache_dir, URL + query)


def test_paid_profile_never_inherits_or_changes_native_default(setup_public, tmp_path):
    from test_gemini_usage import generate_once
    from test_p0_p1 import HYDROGEN, LITE
    from video_mcp.gemini_usage import Usage

    svc, delivery, runner, calls, _ = setup_public
    svc.update_gemini_policy({"paid_enabled": True, "default_api_profile": "paid", "daily_usd": .001, "monthly_usd": 1})
    app = build_mcp_server(svc, delivery=delivery)
    assert invoke(app, source=BV)["status"] == "media_ready"
    assert not calls and not (tmp_path / "gemini_usage.sqlite3").exists()
    def report(**options):
        return invoke(app, source=BV, engine="gemini", **options)
    for options, code in [({}, "PAID_AUTHORIZATION_REQUIRED"), ({"api_profile": "paid"}, "PAID_AUTHORIZATION_REQUIRED"),
                          ({"api_profile": "free"}, "FREE_OVERRIDE_AUTHORIZATION_REQUIRED"),
                          ({"gemini_video_model": LITE}, "MODEL_OVERRIDE_AUTHORIZATION_REQUIRED")]:
        assert report(**options)["error_code"] == code
    free = dict(api_profile="free", free_override_authorized=True)
    paid = dict(api_profile="paid", paid_authorized=True)
    assert report(**free)["status"] == "completed"
    assert report(**paid)["status"] == "completed"
    assert report(**paid)["cache_hit"] and len(calls) == 2
    generate_once(Usage(tmp_path, paid_authorized=True), HYDROGEN)
    assert report(**paid, focus="over budget")["error"]["error_code"] == "GEMINI_PROFILE_ERROR"
    assert report(**free, gemini_video_model=LITE, model_override_authorized=True)["status"] == "completed"
    assert report(**free, focus="unchanged")["status"] == "completed"
    assert calls[-2:] == [("free", LITE), ("free", HYDROGEN)] and len(runner.commands) == 1
    with pytest.raises(ValueError):
        svc.update_runtime_preferences(default_engine="chatgpt")


def test_busy_report_and_503_are_not_retried(setup_public, monkeypatch):
    from video_mcp.gemini_profiles import ProfileError
    svc, delivery, runner, calls, _ = setup_public
    app = build_mcp_server(svc, delivery=delivery)
    monkeypatch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", .02)
    monkeypatch.setattr("video_mcp.server.PROGRESS_WAIT_SECONDS", .05)
    began, release = Event(), Event()
    def pause(*args, **kwargs):
        began.set()
        assert release.wait(5)
        return report_caller(calls)(*args, **kwargs)
    svc.gemini_engine.gemini_caller = pause
    task = invoke(app, source=BV, engine="gemini", focus="paused")
    assert began.wait(5)
    progress = dict(name="get_video_analysis_progress", task_id=task["task_id"])
    assert invoke(app, **progress)["status"] == "running"
    release.set()
    monkeypatch.setattr("video_mcp.server.PROGRESS_WAIT_SECONDS", 5)
    assert invoke(app, **progress)["status"] == "completed"
    assert len(calls) == 1
    monkeypatch.setattr("video_mcp.server.SYNC_WAIT_SECONDS", 10)
    provider = Mock(side_effect=ProfileError("HTTP 503"))
    svc.gemini_engine.gemini_caller = provider
    failed = invoke(app, source=BV, engine="gemini", focus="503")
    assert failed["error"]["error_code"] == "GEMINI_PROFILE_ERROR"
    assert provider.call_count == len(runner.commands) == 1 and not delivery._tickets
    assert invoke(app, source=BV)["status"] == "media_ready"
    assert provider.call_count == len(runner.commands) == 1


def test_cache_failures_do_not_publish_or_replace(setup_public, monkeypatch):
    svc, delivery, runner, _, _ = setup_public
    app = build_mcp_server(svc, delivery=delivery)
    source = uf.parse_source(BV)
    directory = uf.public_directory(svc.settings.cache_dir, source)
    with monkeypatch.context() as patch:
        patch.setattr(uf, "publish_file", Mock(side_effect=uf.MediaCacheAccessDenied("rename")))
        assert invoke(app, source=BV)["error_code"] == "MEDIA_CACHE_ACCESS_DENIED"
    assert not delivery._tickets and not uf.completed_media(directory / "verified")
    assert invoke(app, source=BV)["status"] == "media_ready"
    path = uf.completed_media(directory / "verified")
    before = path.read_bytes()
    for code in (5, 32):
        error = PermissionError("private file")
        error.winerror = code
        with monkeypatch.context() as patch:
            patch.setattr(uf, "readable_media", Mock(side_effect=error))
            result = invoke(app, source=BV)
            assert result["error_code"] == "MEDIA_CACHE_ACCESS_DENIED" and result["stage"] == "media_cache"
            assert ("in use" in result["message"]) == (code == 32)
    assert before == path.read_bytes() and len(runner.commands) == 2


@pytest.mark.parametrize("mode", ["off", "cookie", "public"])
@pytest.mark.parametrize("source", [URL, "https://media.test/clip.mp4"])
@pytest.mark.parametrize("tier,inventory", [("none", "aac"), ("aac", "none")])
def test_disagreement_stays_visual_only_across_consumers_and_restart(setup_public, mode, source, tier, inventory):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=mode != "off",
                     ytdlp_cookies_from_browser="test" if mode == "cookie" else "")
    runner.name, runner.audio = "silent", inventory
    runner.info.update(acodec=tier, formats=[{"acodec": tier}])
    received = []
    caller = report_caller(calls)

    def model(key, model, video, *args, **kwargs):
        received.append(video.read_bytes())
        return caller(key, model, video, *args, **kwargs)

    def boot():
        return VideoMCPService(config, runner=runner, gemini_caller=model)

    first = boot().inspect_video(source, engine="local")
    assert first["result_status"] == "partial" and first["audio_analysis"] == "not_analyzed"
    visual, _ = uf.analysis_video(config, source, runner, frames_only=True)
    assert visual.read_bytes() == runner.clips["silent"].read_bytes() and len(runner.commands) == 1
    svc = boot()
    assert svc.inspect_video(source, engine="local")["result_status"] == "partial"
    plan = dict(engine="gemini", staged_segments=True, adaptive_sampling=True, segment_duration_sec=3)
    for kwargs in (dict(engine="gemini"), plan):
        with pytest.raises(uf.MissingAudioTrack):
            svc.inspect_video(source, **kwargs)
    assert len(runner.commands) == 4 and not (received or calls)
    assert not list(config.cache_dir.rglob("segment-plan.json"))
    assert not list(config.cache_dir.rglob("report.json"))
    if source == URL and mode == "public":
        delivery = NativeDelivery(boot(), "default")
        with pytest.raises(uf.MissingAudioTrack):
            delivery.prepare(uf.parse_source(source), 0, None)
        assert not delivery._tickets and len(runner.commands) == 5

    before = len(runner.commands)
    runner.name, runner.audio = "av", "aac"
    assert boot().inspect_video(source, engine="gemini")["result_status"] == "saved"
    assert svc.inspect_video(source, engine="gemini")["cache_hit"]
    assert svc.inspect_video(source, **plan)["analysis_key"]
    assert received == [runner.clips["av"].read_bytes()] and len(calls) == 1
    assert len(runner.commands) == before + 1


@pytest.mark.parametrize("first", ["frames", "plan"])
@pytest.mark.parametrize("public", [False, True])
def test_silence_cannot_survive_a_later_conflict_or_failed_repair(setup_public, first, public):
    base, _, runner, calls, redirect = setup_public
    config = replace(base.settings, public_bv_cache=public)
    runner.name, runner.audio = "silent", "none"
    plan = dict(engine="gemini", staged_segments=True, adaptive_sampling=True, segment_duration_sec=3)
    svc = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
    if first == "frames":
        uf.analysis_video(config, URL, runner, frames_only=True)
    key = svc.inspect_video(URL, **plan)["analysis_key"]
    old = svc._load_segment_plan(key)
    old_file = pinned_file(config.cache_dir, URL, old)
    stamp = uf.media_stamp(old_file)
    native = NativeDelivery(svc, "default") if public else None
    if native:
        redirect.reset_mock()
        for _ in range(2):
            assert "无声" in native.prepare(uf.parse_source(URL), 0, None)["next_action"]
        assert not redirect.called
    assert runner.probes == len(runner.commands) == 1
    runner.info.update(acodec="none", formats=[{"acodec": "none"}, {"acodec": "aac"}])
    runner.fail = "unable to download fixture"
    assert svc.inspect_video(URL, engine="local")["result_status"] == "partial"
    runner.fail = ""
    restarted = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
    with pytest.raises(uf.MissingAudioTrack):
        restarted.inspect_video(URL, focus="next", **plan)
    if native:
        with pytest.raises(uf.MissingAudioTrack):
            native.prepare(uf.parse_source(URL), 0, None)
        assert len(native._tickets) == 2
    assert not calls
    runner.name, runner.audio = "av", "aac"
    before = len(runner.commands)
    assert restarted.inspect_video(URL, engine="local")["audio_analysis"] == "analyzed"
    new = restarted.inspect_video(URL, **plan)["analysis_key"]
    assert new != key and len(runner.commands) == before + 1
    assert pinned_file(config.cache_dir, URL, old) == old_file and uf.media_stamp(old_file) == stamp
    if native:
        url = native.prepare(uf.parse_source(URL), 0, None)["media_url"]
        with native.open(url.split("/")[-2]) as ticket:
            assert ticket[1].read() == runner.clips["av"].read_bytes()
        assert len(runner.commands) == before + 1


@pytest.mark.parametrize("same", [True, False])
def test_silence_after_unknown_never_occupies_the_audio_repair_slot(setup_public, tmp_path, same):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=False)
    runner.name, runner.audio = "silent", None
    visual, _ = uf.analysis_video(config, URL, runner, frames_only=True)
    stamp = uf.media_stamp(visual)
    if not same:
        alternate = tmp_path / "other-silent.mp4"
        run(["ffmpeg", "-loglevel", "error", "-i", str(visual), "-t", "5", "-c", "copy", str(alternate)], check=True)
        runner.clips = {**runner.clips, "alternate": alternate}
        runner.name = "alternate"
    runner.audio = "none"
    svc = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
    plan = dict(engine="gemini", staged_segments=True, adaptive_sampling=True, segment_duration_sec=3)
    old = svc._load_segment_plan(svc.inspect_video(URL, **plan)["analysis_key"])
    pinned = pinned_file(config.cache_dir, URL, old)
    assert (pinned == visual) == same
    assert pinned.read_bytes() == runner.clips[runner.name].read_bytes()
    assert not (visual.parent / "with-audio").exists()
    assert len(list(visual.parent.rglob("video_low.mp4"))) == (1 if same else 2)
    runner.name, runner.audio = "av", "aac"
    runner.info.update(acodec="aac")
    assert svc.inspect_video(URL, engine="local")["audio_analysis"] == "analyzed"
    new = svc._load_segment_plan(svc.inspect_video(URL, **plan)["analysis_key"])
    assert new["media_store"] == "with-audio"
    assert pinned_file(config.cache_dir, URL, new).read_bytes() == runner.clips["av"].read_bytes()
    assert pinned_file(config.cache_dir, URL, old) == pinned and uf.media_stamp(pinned) == old["media_stamp"]
    assert uf.media_stamp(visual) == stamp and len(runner.commands) == 3 and not calls


@pytest.mark.parametrize("public", [False, True])
def test_reconfirmed_silence_with_different_bytes_preserves_bound_files(setup_public, public, tmp_path):
    base, _, runner, calls, _ = setup_public
    settings = replace(base.settings, public_bv_cache=public)
    runner.clips = dict(runner.clips)
    runner.name, runner.audio = "silent", None
    first, _ = uf.analysis_video(settings, URL, runner, frames_only=True)
    for name, duration in [("short", "4"), ("long", "5")]:
        runner.clips[name] = tmp_path / (name+".mp4")
        run(["ffmpeg", "-loglevel", "error", "-i", str(first), "-t", duration, "-c", "copy",
             str(runner.clips[name])], check=True)
    plan = dict(engine="gemini", adaptive_sampling=True, staged_segments=True, segment_duration_sec=3)
    pinned = []
    for index, name in enumerate(("short", "long", "av")):
        svc = VideoMCPService(settings, runner=runner, gemini_caller=report_caller(calls))
        if index == 1:
            runner.info["acodec"] = "aac"
            assert svc.inspect_video(URL, engine="local", force_refresh=True)["result_status"] == "partial"
        runner.name = name
        runner.audio = "aac" if name == "av" else "none"
        runner.info.update(acodec=runner.audio, formats=[dict(acodec=runner.audio)])
        row = svc.inspect_video(URL, engine="local", force_refresh=True)
        assert row["audio_analysis"] == ("analyzed" if name == "av" else "no_audio")
        snapshot = svc._load_segment_plan(svc.inspect_video(URL, **plan)["analysis_key"])
        path = pinned_file(settings.cache_dir, URL, snapshot)
        assert path.read_bytes() == runner.clips[name].read_bytes() and uf.media_target(settings, URL).cached_path() == path
        pinned.append((snapshot, path, uf.media_stamp(path)))
        if public:
            delivery = NativeDelivery(svc, "default")
            link = delivery.prepare(uf.parse_source(URL), 0, None)["media_url"]
            with delivery.open(link.split("/")[-2]) as ticket:
                assert ticket[1].read() == path.read_bytes()
    assert len({p for _, p, _ in pinned}) == 3 and len(runner.commands) == 5 and not calls
    for snapshot, path, stamp in pinned:
        assert pinned_file(settings.cache_dir, URL, snapshot) == path and uf.media_stamp(path) == stamp
    pinned[1][1].unlink()
    assert pinned_file(settings.cache_dir, URL, pinned[1][0]) is None
    assert uf.media_target(settings, URL).cached_path() == pinned[-1][1]


def test_repair_preserves_unknown_files_in_an_occupied_slot(setup_public):
    base, _, runner, calls, _ = setup_public
    settings = replace(base.settings, public_bv_cache=False)
    work = uf.shared_media_dir(settings.cache_dir, URL)
    occupied = work / "with-audio"
    occupied.mkdir(parents=True)
    for folder in (work, occupied):
        shutil.copyfile(runner.clips["silent"], folder / "video_low.mp4")
    old = occupied / "video_low.mp4"
    old_stamp = uf.media_stamp(old)
    runner.info.update(acodec="aac")
    svc = VideoMCPService(settings, runner=runner, gemini_caller=report_caller(calls))
    assert svc.inspect_video(URL, engine="gemini")["result_status"] == "saved"
    plan = svc.inspect_video(URL, engine="gemini", adaptive_sampling=True, staged_segments=True)
    snapshot = svc._load_segment_plan(plan["analysis_key"])
    new = pinned_file(settings.cache_dir, URL, snapshot)
    assert new != old and new.read_bytes() == runner.clips["av"].read_bytes()
    assert pinned_file(settings.cache_dir, URL, {"media_scope": "", "media_store": "with-audio"}) == old
    assert uf.media_stamp(old) == old_stamp and len(calls) == len(runner.commands) == 1
    assert snapshot["media_store"] == "with-audio.1"


@pytest.mark.parametrize("store", ["with-audio.1/elsewhere", "silent.0", "verified.01", "frames",
                                   "private-with-audio", "public-bv", "analysis-bv", "private-silent", None])
def test_plan_accepts_only_actual_analysis_locations(tmp_path, store):
    with pytest.raises(DeliveryError, match="Invalid media store"):
        uf._bound_location(tmp_path, URL, {"media_scope": "", "media_store": store})


def _restart(service, runner, calls):
    return VideoMCPService(service.settings, runner=runner, gemini_caller=report_caller(calls))


@pytest.mark.parametrize("mode", ["off", "cookie", "public", "ordinary"])
def test_pending_and_refreshed_windows_consume_the_current_proof_but_saved_windows_do_not(setup_public, mode):
    base, _, runner, calls, _ = setup_public
    url = "https://media.test/other.mp4" if mode == "ordinary" else URL
    settings = replace(base.settings, public_bv_cache=mode in ("public", "cookie"),
                       ytdlp_cookies_from_browser="mock" if mode == "cookie" else "")
    svc = VideoMCPService(settings, runner=runner, gemini_caller=report_caller(calls))
    runner.name, runner.audio = "silent", "none"
    plan = dict(engine="gemini", staged_segments=True, adaptive_sampling=True, segment_duration_sec=3)
    key = svc.inspect_video(url, **plan)["analysis_key"]
    saved = svc.inspect_video(analysis_key=key, segment_index=1)
    assert saved["result_status"] == "saved" and len(calls) == 1
    original = svc.cache.report_json_path(saved["cache_key"]).read_bytes()
    runner.info.update(acodec="none", formats=[{"acodec":"none"}, {"acodec":"aac"}])
    assert svc.probe_video(url)["has_audio"] is True
    svc = _restart(svc, runner, calls)
    before = runner.probes
    assert svc.inspect_video(analysis_key=key, segment_index=1)["cache_hit"]
    for index in (2, 1, 2):
        r = svc.inspect_video(analysis_key=key, segment_index=index, force_refresh=index == 1)
        assert r["status"] == "failed" and r["error"]["error_code"] == "MEDIA_DELIVERY_FAILED"
        assert not r["api_requests"]
    assert len(calls) == len(runner.commands) == 1 and runner.probes == before
    assert svc.cache.report_json_path(saved["cache_key"]).read_bytes() == original
    assert svc.get_video_analysis_progress(key)["completed_windows"] == 1
    runner.name, runner.audio = "av", "aac"
    new = svc.inspect_video(url, **plan)["analysis_key"]
    assert new != key and len(runner.commands) == 2
    assert svc.inspect_video(analysis_key=key, segment_index=2)["status"] == "failed"
    assert svc.inspect_video(analysis_key=new, segment_index=2)["result_status"] == "saved"
    assert len(calls) == 2 and svc.inspect_video(analysis_key=key, segment_index=1)["cache_hit"]


@pytest.mark.parametrize("signal", ["first", "probe", "subtitle", "history", "unknown", "cookie", "part"])
def test_metadata_only_observations_are_scoped_and_never_download(setup_public, monkeypatch, signal):
    svc, delivery, runner, calls, _ = setup_public
    src = uf.parse_source(BV)
    runner.name, runner.audio = "silent", "none"
    if signal != "first":
        assert "确认无声" in delivery.prepare(src, 0, None)["next_action"]
    before = len(runner.commands), runner.probes
    runner.info["acodec"] = "aac" if signal != "unknown" else ""
    if signal == "subtitle":
        def with_subs(args):
            if "--skip-download" in args:
                Path(args[args.index("-o")+1]+".en.vtt").write_text(
                    "WEBVTT\n\n00:00:00.000 --> 00:00:01.000\nexample\n", encoding="utf8")
            return runner(args)
        monkeypatch.setattr(svc.local_engine, "runner", with_subs)
        assert svc.inspect_video(URL, engine="local", detail="low")["result_status"] == "saved"
    else:
        observer = svc if signal != "cookie" else VideoMCPService(
            replace(svc.settings, ytdlp_cookies_from_browser="browser"), runner=runner)
        observer.probe_video(URL + ("?p=2" if signal == "part" else ""), history_only=signal == "history")
    assert not calls and (len(runner.commands), runner.probes) == before
    svc = _restart(svc, runner, calls)
    delivery = NativeDelivery(svc, "default")
    if signal in ("probe", "subtitle"):
        work = uf.public_directory(svc.settings.cache_dir, src)
        assert json.loads((work / "verified/video_low.json").read_bytes())["tracks"] == "missing"
        assert not (work / ".audio-required").exists()
    if signal in ("unknown", "history", "cookie", "part"):
        assert "确认无声" in delivery.prepare(src, 0, None)["next_action"]
        assert (len(runner.commands), runner.probes) == before
        return
    with pytest.raises(uf.MissingAudioTrack):
        delivery.prepare(src, 0, None)
    assert not delivery._tickets
    runner.name, runner.audio = "av", "aac"
    link = delivery.prepare(src, 0, None)["media_url"]
    with delivery.open(link.split("/")[-2]) as pair:
        assert pair[1].read() == runner.clips["av"].read_bytes()
    assert len(runner.commands) == before[0] + 2 and runner.probes == before[1] + 2


@pytest.mark.parametrize("direction", ["private-public", "public-private"])
@pytest.mark.parametrize("previous", ["missing", "active", "changed"])
def test_rebuilding_same_content_recovers_an_invalid_binding_without_replaying_windows(
        setup_public, direction, previous):
    base, _, runner, calls, _ = setup_public
    first_public = direction.startswith("public")
    old = VideoMCPService(replace(base.settings, public_bv_cache=first_public), runner=runner,
                          gemini_caller=report_caller(calls))
    opts = dict(engine="gemini", adaptive_sampling=True, staged_segments=True, segment_duration_sec=3)
    key = old.inspect_video(URL, **opts)["analysis_key"]
    snapshot = old._load_segment_plan(key)
    original = pinned_file(base.settings.cache_dir, URL, snapshot)
    a = old.inspect_video(analysis_key=key, segment_index=1)
    original_report = old.cache.report_json_path(a["cache_key"]).read_bytes()
    if previous == "missing":
        original.unlink()
    elif previous == "changed":
        shutil.copyfile(runner.clips["silent"], original)
    new = VideoMCPService(replace(base.settings, public_bv_cache=not first_public), runner=runner,
                          gemini_caller=report_caller(calls))
    for _ in range(2):
        assert new.inspect_video(URL, **opts)["analysis_key"] == key
    current = new._load_segment_plan(key)
    selected = pinned_file(base.settings.cache_dir, URL, current)
    assert current["content_identity"] == snapshot["content_identity"]
    assert selected.read_bytes() == runner.clips["av"].read_bytes()
    assert (selected == original) == (previous == "active")
    assert new.inspect_video(analysis_key=key, segment_index=1)["cache_hit"]
    assert new.cache.report_json_path(a["cache_key"]).read_bytes() == original_report
    assert new.inspect_video(analysis_key=key, segment_index=2)["result_status"] == "saved"
    assert new.get_video_analysis_progress(key)["completed_windows"] == 2
    assert len(calls) == len(runner.commands) == 2


@pytest.mark.parametrize("public", [False, True])
@pytest.mark.parametrize("resolve", ["audio", "silent"])
def test_orphaned_negative_proof_survives_an_interrupted_repair_then_recovers(setup_public, public, resolve):
    base, _, runner, calls, _ = setup_public
    config = replace(base.settings, public_bv_cache=public)
    svc = VideoMCPService(config, runner=runner, gemini_caller=report_caller(calls))
    runner.name = "silent"
    runner.audio = "none"
    plan = dict(engine="gemini", adaptive_sampling=True, staged_segments=True)
    key = svc.inspect_video(URL, **plan)["analysis_key"]
    path = pinned_file(config.cache_dir, URL, svc._load_segment_plan(key))
    proof = path.with_name("video_low.json" if public else "source-tracks.json")
    runner.info.update(acodec="aac")
    assert svc.inspect_video(URL, engine="local")["result_status"] == "partial"
    assert json.loads(proof.read_bytes())["tracks"] == "missing"
    path.unlink()
    runner.fail = "HTTP Error 403: Forbidden"
    with pytest.raises(uf.MediaHTTPForbidden):
        uf.analysis_video(config, URL, runner)
    runner.fail = ""
    svc = _restart(svc, runner, calls)
    delivery = NativeDelivery(svc, "default")
    with pytest.raises(uf.MissingAudioTrack):
        if public:
            delivery.prepare(uf.parse_source(URL), 0, None)
        else:
            svc.inspect_video(URL, **plan)
    assert not delivery._tickets and not calls
    visual, _ = uf.analysis_video(config, URL, runner, frames_only=True)
    assert visual.read_bytes() == runner.clips["silent"].read_bytes()
    assert len(runner.commands) == 4
    if resolve == "audio":
        runner.name, runner.audio = "av", "aac"
    else:
        runner.info.update(acodec="none", formats=[{"acodec":"none"}])
    svc = _restart(svc, runner, calls)
    result = svc.inspect_video(URL, engine="local")
    assert result["audio_analysis"] == ("analyzed" if resolve == "audio" else "no_audio")
    recovered = svc.inspect_video(URL, **plan)["analysis_key"]
    assert (recovered == key) == (resolve == "silent")
    assert svc.inspect_video(analysis_key=recovered, segment_index=1)["result_status"] == "saved"
    if public:
        link = delivery.prepare(uf.parse_source(URL), 0, None)["media_url"]
        with delivery.open(link.split("/")[-2]) as pair:
            assert pair[1].read() == runner.clips[runner.name].read_bytes()
    assert len(runner.commands) == 5 and len(calls) == 1


@pytest.mark.parametrize("public,damage", [(True, "lost"), (True, "invalid"), (False, "invalid")])
def test_unusable_proof_cannot_authorize_work_or_block_recovery_to_independently_qualified_bytes(
        setup_public, public, damage):
    initial, _, runner, calls, _ = setup_public
    old = VideoMCPService(replace(initial.settings, public_bv_cache=public),
                          runner=runner, gemini_caller=report_caller(calls))
    opts = dict(engine="gemini", adaptive_sampling=True, staged_segments=True)
    key = old.inspect_video(URL, **opts)["analysis_key"]
    original = pinned_file(old.settings.cache_dir, URL, old._load_segment_plan(key))
    proof = original.with_name("video_low.json" if public else "source-tracks.json")
    if damage == "lost":
        proof.unlink()
    else:
        proof.write_bytes(b"invalid")
    assert old.inspect_video(analysis_key=key, segment_index=1)["status"] == "failed"
    assert not calls
    new = VideoMCPService(replace(old.settings, public_bv_cache=not public),
                          runner=runner, gemini_caller=report_caller(calls))
    assert new.inspect_video(URL, **opts)["analysis_key"] == key
    recovered = pinned_file(new.settings.cache_dir, URL, new._load_segment_plan(key))
    assert original != recovered and original.read_bytes() == recovered.read_bytes()
    assert new.inspect_video(analysis_key=key, segment_index=1)["result_status"] == "saved"
    assert new.inspect_video(analysis_key=key, segment_index=1)["cache_hit"]
    assert len(calls) == 1 and len(runner.commands) == 2
    assert (proof.read_bytes() if proof.exists() else None) == (b"invalid" if damage == "invalid" else None)


@pytest.mark.parametrize("evidence", ["delivery", "audible", "evicted", "probe", "silent"])
def test_pinned_analysis_uses_evidence_from_a_different_delivery_format(setup_public, tmp_path, evidence):
    svc, delivery, runner, calls, _ = setup_public
    other = tmp_path / "visual.mp4"
    run(["ffmpeg", "-loglevel", "error", "-i", str(runner.clips["silent"]), "-c:v", "mpeg4",
         "-an", str(other)], check=True)
    runner.clips = {**runner.clips, "visual": other}
    runner.name, runner.audio = "visual", "none"
    args = dict(engine="gemini", staged_segments=True, adaptive_sampling=True, segment_duration_sec=3)
    key = svc.inspect_video(URL, **args)["analysis_key"]
    plan = svc._load_segment_plan(key)
    assert plan["media_store"] == "analysis"
    path = pinned_file(svc.settings.cache_dir, URL, plan)
    proof = path.with_suffix(".json")
    original = proof.read_bytes()
    assert svc.inspect_video(analysis_key=key, segment_index=1)["result_status"] == "saved"
    runner.name, runner.audio = ("av", "aac") if evidence in ("delivery", "audible") else ("silent", "none")
    link = delivery.prepare(uf.parse_source(BV), 0, None)["media_url"]
    with delivery.open(link.split("/")[-2]) as pair:
        assert pair[1].read() == runner.clips[runner.name].read_bytes()
    if evidence == "delivery":
        # The measured audio conflicts even without a separate metadata request.
        (path.parents[1] / "verified/video_low.mp4").unlink()
    elif evidence in ("probe", "evicted"):
        # The new observation updates the preferred delivery copy, not the pinned format.
        runner.info["acodec"] = "aac"
        assert svc.probe_video(URL)["has_audio"]
        assert proof.read_bytes() == original
        if evidence == "evicted":
            (path.parents[1] / "verified/video_low.mp4").unlink()
    svc = _restart(svc, runner, calls)
    before = runner.probes
    assert svc.inspect_video(analysis_key=key, segment_index=1)["cache_hit"]
    second = svc.inspect_video(analysis_key=key, segment_index=2)
    assert len(runner.commands) == 2 and path.read_bytes() == other.read_bytes()
    if evidence == "silent":
        assert second["result_status"] == "saved" and len(calls) == 2
        assert proof.read_bytes() == original
    else:
        assert second["status"] == "failed" and second["error"]["error_code"] == "MEDIA_DELIVERY_FAILED"
        assert not second["api_requests"] and len(calls) == 1 and runner.probes == before
        assert json.loads(proof.read_bytes())["tracks"] == "missing"
        assert svc.inspect_video(analysis_key=key, segment_index=1)["cache_hit"]

from contextlib import closing
from types import SimpleNamespace
import sqlite3
import json
from google import genai
import pytest

from test_v222_diagnostics import prepare
from video_mcp.gemini_profiles import PaidAuthorizationRequired, ProfileError
from video_mcp.gemini_usage import Usage
from video_mcp.models import VideoMetadata
from video_mcp.service import VideoMCPService


def fail_update(root):
    with closing(Usage(root).connect()) as db:
        db.execute("""CREATE TRIGGER reject_finish BEFORE UPDATE ON requests
                      BEGIN SELECT RAISE(ABORT,'fixture ledger unavailable'); END""")


def mock_success(monkeypatch, tmp_path):
    svc, media, steps = prepare(tmp_path,monkeypatch,{},paid=True)
    client = genai.Client()
    generate = client.models.generate_content
    def success(**kwargs):
        response = generate(**kwargs)
        response.text = '{"segments":[{"start_sec":0,"end_sec":2,"visual":"Saved evidence."}]}'
        response.response_id = "resp-fixture"
        response.sdk_http_response = SimpleNamespace(headers={"x-goog-request-id":"req-fixture"})
        return response
    monkeypatch.setattr(client.models,"generate_content",success)
    for name in ("media","engines"):
        monkeypatch.setattr(f"video_mcp.{name}.probe_video",
                            lambda *a, **kw: VideoMetadata(str(media),"local",duration_sec=4))
    monkeypatch.setattr("video_mcp.adaptive.encode_clip",lambda *_:media)
    return svc,media,steps


def test_t05_t06_t32_paid_success_durable_and_fresh_checks(tmp_path,monkeypatch):
    svc,media,steps = mock_success(monkeypatch,tmp_path)
    approved = dict(api_profile="paid",paid_authorized=True)
    plan = svc.inspect_video(str(media),staged_segments=True,adaptive_sampling=True,segment_duration_sec=2,**approved)
    first = dict(analysis_key=plan["analysis_key"],segment_index=1)
    second = dict(analysis_key=plan["analysis_key"],segment_index=2)
    fail_update(tmp_path)
    result = svc.inspect_video(**first)
    assert result["status"] == "complete" and result["result_status"] == "saved"
    receipt, = result["api_requests"]
    assert receipt["upstream_status"] == "succeeded" and receipt["ledger_status"] == "pending"
    assert receipt["estimated_cost_usd"] is None and result["estimated_cost_usd"] is None
    assert receipt["request_id"] == "req-fixture" and receipt["response_id"] == "resp-fixture"
    assert receipt["ledger_diagnostic_id"] and receipt["tokens"]["totalTokenCount"] == 62
    assert steps.count("generate_content") == steps.count("files_upload") == 1
    print("T05",json.dumps(receipt),steps)
    usage = Usage(tmp_path)
    with closing(usage.connect()) as db:
        row, = db.execute("SELECT id,status,cost_micro,diagnostic_id FROM requests").fetchall()
        assert row[1:] == ("pending",None,receipt["diagnostic_id"])
        db.execute("DROP TRIGGER reject_finish")
    assert usage.summary(svc.gemini_admin().policy)["budget"]["daily"]["remaining_usd"] is None
    svc = VideoMCPService(svc.settings)
    before = steps.copy()
    assert svc.inspect_video(**first)["cache_hit"]
    for args in (second,dict(first,force_refresh=True,paid_authorized=True)):
        blocked = svc.inspect_video(**args)
        assert blocked["status"] == "failed" and "pending" in blocked["error"]["message"]
    for force in (False,True):
        with pytest.raises(ProfileError,match="pending"):
            svc.inspect_video(str(media),force_refresh=force,**approved)
    with pytest.raises(PaidAuthorizationRequired):
        svc.inspect_video(**first,force_refresh=True)
    saved = svc.read_timeline_chunk(result["cache_key"])
    assert saved["segments"][0]["visual"] == "Saved evidence."
    pending, = saved["pending_usage"]
    assert pending["request_id"] == "req-fixture" and pending["ledger_status"] == "pending"
    assert pending["tokens"] == receipt["tokens"] and pending["diagnostic_id"] == receipt["diagnostic_id"]
    assert steps == before
    print("T32 subsequent window, refresh and new paid while unverified: new SDK steps",steps[len(before):])
    # Simulate a verified manual reconciliation, never issue a replacement request.
    usage.finish(row[0],"ok",receipt["tokens"],165,receipt["elapsed_sec"])
    with pytest.raises(PaidAuthorizationRequired):
        svc.inspect_video(str(media),api_profile="paid")
    policy = svc.gemini_admin().policy
    svc.update_gemini_policy({**policy,"daily_usd":0,"monthly_usd":0.0001})
    assert "monthly budget" in svc.inspect_video(**second)["error"]["message"]
    assert steps == before
    svc.update_gemini_policy(policy)
    assert steps == before
    resumed = svc.inspect_video(**second)
    assert resumed["api_requests"][0]["ledger_status"] == "recorded"
    assert steps.count("generate_content") == steps.count("files_upload") == 2
    assert svc.inspect_video(**first)["cache_hit"]
    print("T32 after reconciliation and explicit next window",steps[len(before):])


@pytest.mark.parametrize("during",["begin","finish"])
def test_t05_free_warns_and_saves_once(tmp_path,monkeypatch,during):
    svc,media,steps = prepare(tmp_path,monkeypatch,{})
    if during == "finish":
        fail_update(tmp_path)
    else:
        def broken(*args,**kwargs):
            raise sqlite3.OperationalError("fixture")
        monkeypatch.setattr(Usage,"begin",broken)
    result = svc.inspect_video(str(media))
    receipt, = result["api_requests"]
    assert receipt["profile"] == "free" and receipt["ledger_status"] == "pending"
    assert receipt["warning"] in result["warnings"] and receipt["estimated_cost_usd"] is None
    assert svc.read_timeline_chunk(result["cache_key"])["summary"] == "synthetic success"
    assert svc.inspect_video(str(media))["cache_hit"] and steps.count("generate_content") == 1


def test_t06_unreadable_ledger_even_when_limits_off(tmp_path,monkeypatch):
    svc,media,steps = mock_success(monkeypatch,tmp_path)
    svc.update_gemini_policy(dict(paid_enabled=True,daily_usd=0,monthly_usd=0))
    def broken(*args):
        raise sqlite3.OperationalError("unavailable")
    with monkeypatch.context() as patch:
        patch.setattr(Usage,"connect",broken)
        with pytest.raises(ProfileError,match="budget unverified"):
            svc.inspect_video(str(media),api_profile="paid",paid_authorized=True)
        assert steps == []
    assert svc.inspect_video(str(media),api_profile="paid",paid_authorized=True)["result_status"]=="saved"
    assert steps.count("generate_content")==1


def test_t06_reverify_after_upload(tmp_path,monkeypatch):
    svc,media,steps = mock_success(monkeypatch,tmp_path)
    client = genai.Client()
    upload = client.files.upload
    def revoke(**kwargs):
        svc.update_gemini_policy({"paid_enabled":False})
        return upload(**kwargs)
    monkeypatch.setattr(client.files,"upload",revoke)
    with pytest.raises(ProfileError,match="unavailable"):
        svc.inspect_video(str(media),api_profile="paid",paid_authorized=True)
    assert steps == ["files_upload","files_delete","client_close"]


def test_t06_unstaged_paid_stops_before_second_upload(tmp_path,monkeypatch):
    svc,media,steps = mock_success(monkeypatch,tmp_path)
    fail_update(tmp_path)
    result = svc.inspect_video(str(media),api_profile="paid",paid_authorized=True,
                               adaptive_sampling=True,segment_duration_sec=2)
    assert steps.count("generate_content") == steps.count("files_upload") == 1
    assert result["adaptive_segments"][1]["status"] == "failed"
    assert "pending" in result["adaptive_segments"][1]["error"]["message"]
    assert svc.read_timeline_chunk(result["cache_key"])["segments"][0]["visual"]=="Saved evidence."

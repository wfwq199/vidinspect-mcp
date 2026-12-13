from types import SimpleNamespace as NS

import pytest

from video_manager import video_gui, keyframes
from video_manager.operations import OperationError
from video_mcp.config import Settings
from video_mcp.service import VideoMCPService


def test_t06_desktop_forwards_only_confirmed_paid(monkeypatch):
    calls = []
    app = NS(root=None,active=set(),submit=lambda label, job, done, **kw:job())
    panel = NS(app=app,config=None)
    monkeypatch.setattr(video_gui,"call_backend",lambda cfg, action, payload:calls.append(payload.copy()))
    approval = iter((False,True))
    monkeypatch.setattr("tkinter.messagebox.askyesno",lambda *a,**kw:next(approval))
    payload = dict(source="fixture.mp4",api_profile="paid")
    video_gui.VideoPanel.analyze(panel,"analyze",payload=payload.copy())
    assert not calls
    video_gui.VideoPanel.analyze(panel,"analyze",payload=payload.copy())
    assert calls == [{**payload,"paid_authorized":True}]


def test_t06_frame_reuses_paid_gate(tmp_path,monkeypatch):
    from video_mcp.gemini_usage import Usage
    from datetime import date

    monkeypatch.setenv("GEMINI_API_KEY_PAID","synthetic-test")
    service = VideoMCPService(Settings("gemini-4-hydrogen",tmp_path,6000,"","ffmpeg","ffprobe","yt-dlp"))
    policy = dict(paid_enabled=True,daily_usd=2,monthly_usd=2)
    service.update_gemini_policy(policy)
    image = tmp_path/"frame.png"
    image.write_bytes(b"fixture")
    payload = dict(path=str(image),timestamp=1,api_profile="paid")
    monkeypatch.setattr(keyframes,"desktop_service",lambda cfg:(None,service))
    monkeypatch.setattr("video_mcp.gemini_profiles.client_for",lambda profile:pytest.fail("client created"))
    with pytest.raises(OperationError,match="authorization"):
        keyframes.analyze_frame(NS(data_dir=tmp_path),payload)
    Usage(tmp_path,paid_authorized=True).begin(date.today().isoformat(),"paid","fixture",policy)
    with pytest.raises(OperationError,match="pending"):
        keyframes.analyze_frame(NS(data_dir=tmp_path),{**payload,"paid_authorized":True})


@pytest.mark.parametrize("profile,approval", [("free", True), ("paid", False), ("paid", True)])
def test_t41_explicit_model_only_prompts_for_paid(monkeypatch, profile, approval):
    from unittest.mock import Mock
    prompt, backend = Mock(return_value=approval), Mock()
    monkeypatch.setattr("tkinter.messagebox.askyesno", prompt)
    monkeypatch.setattr(video_gui, "call_backend", backend)
    panel = NS(app=NS(root=None, active=set(), submit=lambda label, job, done, **kw: job()), config=None)
    payload = dict(source="fixture.mp4", api_profile=profile, gemini_video_model="gemini-fixture")
    video_gui.VideoPanel.analyze(panel, "analyze", payload=payload.copy())
    assert prompt.call_count == int(profile == "paid")
    if profile == "paid":
        assert "Paid" in prompt.call_args.args[0] and "gemini-fixture" in prompt.call_args.args[1]
    if not approval:
        backend.assert_not_called()
        return
    if profile == "paid":
        payload["paid_authorized"] = True
    backend.assert_called_once_with(None, "analyze", payload)
    report = dict(job_id=1, global_analysis_defaults={}, requested_analysis=payload,
                  effective_analysis=dict(**payload, video_fps=2, media_resolution="medium", thinking_level="auto"),
                  elapsed=1, local_analysis_frames=0, cache_hits=0, segments=[], timeline=[])
    assert f"{profile.capitalize()} / gemini-fixture" in video_gui.visual_report(report)

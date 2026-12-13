"""Offline checks for the Windows workspace. No services or keys are needed."""
import sys
from unittest.mock import Mock

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows desktop")


@pytest.fixture
def console(tmp_path, monkeypatch):
    import tkinter as tk
    from video_manager.config import Config
    from video_manager.gui import ManagerApp

    root = tk.Tk()
    root.withdraw()
    errors = []
    root.report_callback_exception = lambda *args: errors.append(args)
    app = ManagerApp(root, Config.load(tmp_path / "manager.json"), refresh=False)
    monkeypatch.setattr(app, "submit", Mock())
    yield app
    app.close()
    assert not errors


def load_defaults(app, monkeypatch):
    from video_manager import video_gui
    prefs = dict(detail="balanced", video_fps=1, media_resolution="medium",
                 adaptive_sampling=False, segment_duration_sec=120, thinking_level="auto",
                 profile_analysis={"free": {"video_fps": 2}, "paid": {"video_fps": 4}})
    backend = Mock(return_value=prefs)
    monkeypatch.setattr(video_gui, "call_backend", backend)
    app.submit.side_effect = lambda msg, job, done, **kw: done(job())
    app.video.load_global_settings()
    return backend


def test_navigation_and_collapsed_options(console):
    ws = console.workspace
    assert ws.current == "视频分析"
    assert len(ws.pages) == 7
    for title in ws.nav:
        ws.show(title)
        console.root.update_idletasks()
        assert ws.canvas.itemcget(ws.slot, "window") == str(ws.pages[title])
    ws.show("视频分析")
    video = console.video
    video.toggle_options()
    assert video.advanced.winfo_manager() == "pack"
    video.toggle_options()
    assert not video.advanced.winfo_manager()
    console.set_text(video.report_view, "example")
    assert not video.report_view.empty.winfo_manager()
    console.submit.assert_not_called()


@pytest.mark.parametrize("policy_first", [True, False])
def test_default_paid_preview_never_approves_an_analysis(console, monkeypatch, policy_first):
    panel = console.video
    if policy_first:
        panel.set_default_profile("paid")
    load_defaults(console, monkeypatch)
    if not policy_first:
        panel.set_default_profile("paid")
    assert float(panel.fps.get()) == 4
    panel.source.set("fixture.mp4")
    assert not ({"api_profile", "paid_authorized", "fps"} & panel.get_payload().keys())
    console.submit.reset_mock()
    panel.analyze("analyze")
    console.submit.assert_not_called()
    assert "Paid" in console.status.get()
    panel.run_profile.set("free")
    panel.apply_profile_defaults(event=True)
    assert float(panel.fps.get()) == 2
    panel.fps.set("7")
    panel.set_default_profile("paid")
    assert panel.get_payload()["fps"] == 7


def test_inheritance_and_preview(console, monkeypatch):
    backend = load_defaults(console, monkeypatch)
    panel = console.video
    control = panel.run_model_control
    control.set_choices(("gemini-example",))
    control.current(1)
    assert panel.get_payload()["gemini_video_model"] == "gemini-example"
    control.current(0)
    assert "gemini_video_model" not in panel.get_payload()
    paid = panel.profile_fields["paid"]
    paid["video_fps"].set("")
    panel.global_fields["video_fps"].set("1.5")
    assert "1.5 FPS" in panel.preview_defaults["paid"].get()
    assert "2 FPS" in panel.preview_defaults["free"].get()
    panel.global_fields["adaptive_sampling"].set(True)
    assert "120 秒" in panel.preview_defaults["paid"].get()
    paid["adaptive_sampling"].set("关闭")
    assert "整段" in panel.preview_defaults["paid"].get()
    monkeypatch.setattr(console.models, "refresh", Mock())
    panel.load_global_settings("save-analysis-settings")
    saved = backend.call_args.args[-1]["profile_analysis"]
    assert saved["paid"]["adaptive_sampling"] is False
    assert saved["free"]["adaptive_sampling"] is None
    assert saved["paid"]["video_fps"] == ""
    assert saved["paid"]["thinking_level"] == ""


def test_services_cancel(console, monkeypatch):
    monkeypatch.setattr("tkinter.messagebox.askyesno", lambda *args, **kwargs: False)
    console.control("restart", "all")
    console.control("stop", "mcp")
    console.submit.assert_not_called()

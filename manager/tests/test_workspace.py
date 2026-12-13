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


def model_overview():
    return dict(policy=dict(free_enabled=True, paid_enabled=False, default_api_profile="free",
                            daily_usd=0.0, monthly_usd=10.0, disabled_models=[], custom_models=[]),
                profiles=dict(free=True, paid=True), default_models=dict(free="a", paid="b"),
                models=[{"model_id": "a", "enabled": True}], duplicate_keys=False,
                usage=dict(daily=[], monthly=[]))


def test_profile_toggles_show_effective_and_unsaved_states(console):
    from tkinter import ttk

    panel = console.models
    state = model_overview()
    panel.display(state)
    assert "已保存" in panel.policy_status.get()
    style = ttk.Style(console.root)
    if "vista" in style.theme_names():
        assert "Profile.Checkbutton.indicator" in str(style.layout("Profile.TCheckbutton"))
    for name in ("paid", "free", "paid", "free"):
        panel.switches[name].invoke()
        for profile, switch in panel.switches.items():
            enabled = panel.values[profile + "_enabled"].get()
            assert enabled == switch.instate(["selected"])
            assert ("已启用" if enabled else "已停用") in switch.cget("text")
        assert "确认" in panel.switches["paid"].cget("text")
        assert ("默认 Free 已停用" in panel.policy_status.get()) != panel.values["free_enabled"].get()
    assert "已保存" in panel.policy_status.get()
    panel.values["default_api_profile"].set("paid")
    assert "默认 Paid 已停用" in panel.policy_status.get()
    panel.toggle_model()
    console.submit.assert_not_called()
    panel.save_policy()
    console.submit.assert_called_once()
    # The backend has not acknowledged the edit. A failure must leave it unsaved.
    assert "尚未保存" in panel.policy_status.get()
    assert state["policy"]["default_api_profile"] == "free"
    panel.display(state)
    assert "已保存" in panel.policy_status.get()
    assert panel.values["default_api_profile"].get() == "free"


def test_model_check_never_overwrites_key_or_applies_stale_result(console):
    panel = console.models
    panel.display(model_overview())
    panel.key_profile.set("paid")
    panel.profile.set("free")
    panel.model.set("gemini-4-neon")
    before = panel.key_status.get()
    panel.check_model()
    done = console.submit.call_args.args[2]
    result = {"state": "Free · gemini-4-neon 已查到模型信息，未验证调用权限或配额。"}
    done(result)
    assert panel.model_status.get() == result["state"]
    assert panel.key_status.get() == before
    panel.model.set("gemini-4-carbon")
    done(result)
    assert "neon" not in panel.model_status.get()
    panel.model.set("gemini-4-neon")
    panel.profile.set("paid")
    done(result)
    assert "neon" not in panel.model_status.get()
    assert panel.key_status.get() == before


@pytest.mark.parametrize("field, value, dirty", [
    ("daily_usd", "0", False), ("monthly_usd", "10.00", False),
    ("monthly_usd", "2", True), ("daily_usd", "", True),
    ("daily_usd", "nan", True), ("daily_usd", "-1", True),
])
def test_budget_equality(console, field, value, dirty):
    panel = console.models
    panel.display(model_overview())
    panel.values[field].set(value)
    assert panel.policy_dirty is dirty
    panel.add_model()
    assert console.submit.called == (not dirty)


@pytest.mark.parametrize("operation", ["save_key", "set_default", "toggle_model", "add_model"])
def test_protect_policy_before_submit(console, operation):
    panel = console.models
    panel.display(model_overview())
    panel.key.set("test-only")
    panel.values["monthly_usd"].set("2")
    getattr(panel, operation)()
    console.submit.assert_not_called()
    assert panel.key.get() == "test-only"
    assert panel.policy_dirty and panel.values["monthly_usd"].get() == "2"


@pytest.mark.parametrize("operation", ["save_key", "set_default", "save_policy", "refresh"])
def test_policy_edits_during_request(console, operation):
    panel = console.models
    panel.display(model_overview())
    panel.key.set("test-only")
    reply = model_overview()
    if operation == "save_policy":
        panel.values["monthly_usd"].set("7")
        reply["policy"]["monthly_usd"] = 7.0
    getattr(panel, operation)()
    done = console.submit.call_args.args[2]
    panel.values["monthly_usd"].set("2")
    panel.values["paid_enabled"].set(True)
    done(reply)
    assert panel.values["monthly_usd"].get() == "2"
    assert panel.values["paid_enabled"].get() and panel.policy_dirty
    assert panel.data["policy"]["paid_enabled"] is False


def test_refresh_discards_only_with_confirmation(console, monkeypatch):
    panel = console.models
    panel.display(model_overview())
    panel.values["daily_usd"].set("1")
    panel.refresh()
    console.submit.call_args.args[2](model_overview())
    assert panel.policy_dirty and panel.values["daily_usd"].get() == "1"
    answer = Mock(side_effect=[False, True])
    monkeypatch.setattr("video_manager.models_gui.messagebox.askyesno", answer)
    console.submit.reset_mock()
    panel.reload_policy()
    console.submit.assert_not_called()
    panel.reload_policy()
    console.submit.call_args.args[2](model_overview())
    assert not panel.policy_dirty and panel.values["daily_usd"].get() == "0.0"


def test_key_overview_and_stale_status(console):
    from tkinter import ttk

    panel = console.models
    panel.display(model_overview())
    overview = panel.key_status.get()
    panel.test_key()
    key_done = console.submit.call_args.args[2]
    key_failed = console.submit.call_args.kwargs["failed"]
    key_failed("current error")
    assert console.status.get() == "current error"
    key_done({"state": "checked"})
    assert panel.key_result.get() == "checked" and panel.key_status.get() == overview
    panel.key_profile.set("paid")
    panel.check_model()
    model_done = console.submit.call_args.args[2]
    model_failed = console.submit.call_args.kwargs["failed"]
    original = panel.model.get()
    panel.model.set("another")
    panel.model.set(original)
    panel.key_profile.set("free")
    console.status.set("new status")
    key_failed("old key error")
    model_failed("old model error")
    assert console.status.get() == "new status"
    for done in (key_done, model_done):
        done({"state": "old"})
        assert console.status.get() == "new status"
    assert panel.key_status.get() == overview and not panel.key_result.get()
    style = ttk.Style(console.root)
    if "vista" in style.theme_names():
        assert "Profile.Checkbutton.indicator" in str(style.layout("TCheckbutton"))


@pytest.mark.parametrize("action, pending", [
    ("test_key", "正在测试已存密钥…"), ("check_model", "正在查询模型信息…"),
])
def test_query_pending_status(console, action, pending):
    panel = console.models
    panel.display(model_overview())
    field = panel.key_profile if action == "test_key" else panel.profile

    def submit(message, job, done, **kwargs):
        if message:
            console.status.set(message)

    console.submit.side_effect = submit
    query = getattr(panel, action)
    query()
    assert console.status.get() == pending
    done = console.submit.call_args.args[2]
    failed = console.submit.call_args.kwargs["failed"]
    console.active.add("models")
    panel.test_key()
    panel.check_model()
    assert console.submit.call_count == 1 and console.status.get() == pending
    console.active.clear()
    field.set("paid")
    assert console.status.get() != pending
    console.status.set("new status")
    done({"state": "stale"})
    failed("stale")
    assert console.status.get() == "new status"
    query()
    assert console.status.get() == pending
    console.submit.call_args.kwargs["failed"]("failed")
    assert console.status.get() == "failed"
    query()
    console.submit.call_args.args[2]({"state": "ok"})
    assert "完成" in console.status.get()

from types import SimpleNamespace
from unittest.mock import Mock

import pytest

from video_manager.events import emit
from video_manager.history import aggregate, rows_in_period, save_job
from video_manager.supervisor import WindowsJob
from video_manager.video_gui import VideoPanel


def test_mixed_historical_fps_and_empty_totals(tmp_path):
    assert aggregate([])["tokens"] is None
    for fps in (2, "2.0", None, ""):
        save_job(tmp_path, {"fps": fps, "scope": [0, None]})
    totals = aggregate(rows_in_period(tmp_path, "今天"))
    assert totals["fps"] == {2.0: 2, None: 2}
    assert totals["tokens"] is None and totals["duration"] == 0


def test_retry_requests_new_analysis():
    attempt = {"source": "video.mp4", "api_profile": "free"}
    panel = SimpleNamespace(last_attempt=attempt, analyze=Mock())
    VideoPanel.retry(panel)
    panel.analyze.assert_called_once_with("analyze", payload={**attempt, "force_refresh": True})
    assert "force_refresh" not in attempt


def test_log_rotation_sharing_violation_and_write_failure(tmp_path, monkeypatch):
    path = tmp_path / "logs" / "mcp.log"
    emit(tmp_path, "mcp", "first")
    monkeypatch.setattr("video_manager.events.MAX_LOG_BYTES", 1)

    def sharing_violation(*_):
        raise PermissionError("log is open")
    monkeypatch.setattr(type(path), "replace", sharing_violation)
    emit(tmp_path, "mcp", "second")
    assert "second" in path.read_text(encoding="utf-8")
    # A parent that is a file forces a real directory/write error.
    emit(path, "tunnel", "continues")


def test_attach_failure_kills_suspended_child_before_context_wait(monkeypatch):
    child = Mock()
    child.poll.return_value = None
    popen = Mock()
    popen.__enter__ = Mock(return_value=child)
    popen.__exit__ = Mock(return_value=False)
    monkeypatch.setattr("video_manager.supervisor.subprocess.Popen", Mock(return_value=popen))
    job = WindowsJob()
    job.attach = Mock(side_effect=RuntimeError("attach failed"))
    job.terminate = Mock()
    with pytest.raises(RuntimeError, match="attach failed"), job.start(["fake.exe"]):
        pytest.fail("unattached child must never be yielded")
    child.kill.assert_called_once_with()
    job.terminate.assert_called_once_with()
    popen.__exit__.assert_called_once()


def test_policy_save_waits_for_model_overview():
    from video_manager.models_gui import ModelsPanel

    panel = SimpleNamespace(data={}, app=SimpleNamespace(status=Mock()), request=Mock())
    ModelsPanel.save_policy(panel, disabled_models=["example-model"])
    panel.request.assert_not_called()


def test_gui_closes_after_active_work_finishes(monkeypatch):
    from video_manager.gui import ManagerApp

    future = Mock()
    executor = Mock()
    executor.submit.return_value = future
    app = SimpleNamespace(closing=False, active=set(), status=Mock(), executor=executor, root=Mock())
    app.close = lambda: ManagerApp.close(app)
    monkeypatch.setattr("video_manager.gui.messagebox.askyesno", lambda *_a, **_kw: True)
    done = Mock()
    ManagerApp.submit(app, "Working", Mock(), done, lane="analysis")
    app.close()
    assert app.closing
    app.root.destroy.assert_not_called()
    callback = app.root.after.call_args.args[1]
    future.done.return_value = True
    callback()
    assert not app.active
    app.root.destroy.assert_called_once_with()


def test_model_availability_uses_only_models_get(monkeypatch, tmp_path):
    from video_manager.model_admin import administer
    from video_mcp.gemini_profiles import Profile

    profile = Profile("free", "fixture-key")
    registry = SimpleNamespace(credentials={"free": profile})
    service = SimpleNamespace(gemini_admin=lambda: registry)
    monkeypatch.setattr("video_manager.model_admin.atomic_bytes", Mock(side_effect=AssertionError("unexpected write")))
    monkeypatch.setattr("video_mcp.service.VideoMCPService", lambda _settings: service)
    client = Mock()
    context = Mock()
    context.__enter__ = Mock(return_value=client)
    context.__exit__ = Mock(return_value=False)
    factory = Mock(return_value=context)
    monkeypatch.setattr("video_mcp.gemini_profiles.client_for", factory)
    result = administer(SimpleNamespace(project=tmp_path), "model-check", {"profile": "free", "model": "model-test"})
    assert "Free · model-test" in result["state"] and "未验证调用权限或配额" in result["state"]
    factory.assert_called_once_with(profile)
    assert client.models.method_calls == [("get", (), {"model": "model-test"})]

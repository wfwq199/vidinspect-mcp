"""Verify GUI startup failures without opening a dialog or starting a service."""
import importlib.util
from pathlib import Path
import subprocess
import sys
from unittest.mock import Mock

ROOT = Path(__file__).resolve().parents[1]


def test_broken_config_reports_actionable_message_without_contents(tmp_path):
    config = tmp_path / "broken.json"
    config.write_text('{"private-value":NOT_JSON}', encoding="utf-8")
    child = subprocess.run([sys.executable, "-B", str(ROOT / "manager.py"),
                            "--config", str(config), "--smoke-test"], capture_output=True,
                           encoding="utf-8", errors="replace", timeout=15)
    assert child.returncode == 1
    assert "manager.json" in child.stderr and "JSONDecodeError" in child.stderr
    assert "private-value" not in child.stderr and "Traceback" not in child.stderr


def test_pythonw_reports_missing_tk_without_importing_it(monkeypatch):
    import ctypes
    spec = importlib.util.spec_from_file_location("manager_start", ROOT / "manager.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    dialog = Mock()
    monkeypatch.setattr(ctypes.windll.user32, "MessageBoxW", dialog)
    monkeypatch.setattr(sys, "stderr", None)
    module.show_startup_error(ImportError("private-value"))
    dialog.assert_called_once()
    message = dialog.call_args.args[1]
    assert "Tkinter" in message and "private-value" not in message

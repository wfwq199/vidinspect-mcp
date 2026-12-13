"""Machine-readable diagnostics should work even in incomplete installations."""
import json

import pytest

from video_mcp import check_cli


@pytest.mark.parametrize("missing", [None, "python", "mcp", "ffmpeg", "ffprobe", "PIL", "google.genai"])
def test_strict_only_checks_core_tools(missing, tmp_path, monkeypatch, capsys):
    monkeypatch.chdir(tmp_path)
    def available(name):
        return name != missing and not (missing == "mcp" and name.startswith("mcp."))

    report = check_cli.collect_environment_report(
        configured_profiles=set(),
        pkg_fn=available,
        which_fn=lambda name: name if name in {"ffmpeg", "ffprobe"} and name != missing else None,
    )
    if missing == "python":
        next(dep for dep in report["dependencies"] if dep["name"] == "python")["available"] = False
    monkeypatch.setattr(check_cli, "collect_environment_report", lambda **kwargs: report)
    assert check_cli.main([]) == 0
    capsys.readouterr()
    assert check_cli.main(["--strict", "--json"]) == int(missing is not None)
    assert json.loads(capsys.readouterr().out) == report
    assert check_cli.main(["--strict"]) == int(missing is not None)
    assert "Engine Readiness" in capsys.readouterr().out

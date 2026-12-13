import json
from unittest.mock import Mock

import pytest

from test_p0_p1 import fixture, report_caller
from video_mcp import analysis_preferences as prefs


@pytest.mark.parametrize("value,field", [("{","JSON"), ("[]","JSON"),
    ('{"profile_analysis":{"free":{"video_fps":"sensitive-fixture-value"}}}',"profile_analysis.free.video_fps"),
    ('{"media_resolution":"sensitive-fixture-value"}',"media_resolution"),
    ('{"gemini_profiles":{"paid_enabled":"sensitive-fixture-value"}}',"gemini_profiles")])
def test_t25_corruption_same_failure_and_no_overwrite(tmp_path, monkeypatch, value, field):
    svc, _, _ = fixture(tmp_path, None, monkeypatch)
    path = tmp_path / "runtime_prefs.json"
    path.write_text(value)
    errors = []
    for action in (svc.get_runtime_preferences,svc.gemini_admin,lambda:svc.update_runtime_preferences(video_fps=1)):
        with pytest.raises(prefs.PreferencesError) as error:
            action()
        errors.append(str(error.value))
    assert len(set(errors)) == 1 and field in errors[0] and str(path) in errors[0]
    assert "sensitive-fixture-value" not in errors[0] and "Error" in errors[0]
    assert path.read_text() == value


def test_t25_snapshot_and_merge(tmp_path, monkeypatch):
    calls = []
    svc, source, _ = fixture(tmp_path, report_caller(calls), monkeypatch)
    path = tmp_path / "runtime_prefs.json"
    path.unlink()
    assert svc.get_runtime_preferences()["video_fps"] == 1
    path.write_text(json.dumps({"profile_analysis":{"free":{"video_fps":4,"future":3}},
                                "gemini_profiles":{"free_enabled":True,"unknown":7},"keep":42}))
    svc.update_runtime_preferences(profile_analysis={"free":{"media_resolution":"high"}})
    snapshot = json.loads(path.read_bytes())
    assert snapshot["profile_analysis"]["free"] == dict(video_fps=4, future=3, media_resolution="high")
    assert snapshot["keep"] == 42 and snapshot["gemini_profiles"]["unknown"] == 7
    read = Mock(wraps=prefs.read_preferences_file)
    monkeypatch.setattr(prefs, "read_preferences_file", read)
    _, execute = svc.prepare_analysis(str(source))
    path.write_text('{"video_fps": 7}')
    assert execute()["effective_analysis"]["video_fps"] == 4 and read.call_count == 1
    print("T25 Free snapshot reads",read.call_count)
    assert svc.inspect_video(str(source))["effective_analysis"]["video_fps"] == 7

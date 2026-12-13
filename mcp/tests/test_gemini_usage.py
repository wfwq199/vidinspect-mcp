from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import date
import sqlite3
from types import SimpleNamespace

import pytest

from test_p0_p1 import fixture, report_caller
from video_mcp.gemini_profiles import Profile, ProfileError
from video_mcp.gemini_usage import Usage, generate


def policy():
    return {"paid_enabled": True, "daily_usd": 0.001, "monthly_usd": 0.01}


def generate_once(usage, model, *, tokens=True, limits=None):
    metadata = SimpleNamespace(prompt_token_count=1000, candidates_token_count=100,
                               thoughts_token_count=10, total_token_count=1110) if tokens else None
    client = SimpleNamespace(models=SimpleNamespace(generate_content=lambda **_: SimpleNamespace(usage_metadata=metadata)))
    return generate(client, model, ["fixture"], None, profile=Profile("paid", "test-key"), policy=limits or policy(), usage=usage)[1]


def test_paid_threshold_uses_reported_cost_after_generation(tmp_path):
    usage = Usage(tmp_path, paid_authorized=True)
    receipt = generate_once(usage, "gemini-4-hydrogen")
    assert receipt["tokens"]["totalTokenCount"] == 1110
    assert receipt["estimated_cost_usd"] == pytest.approx(0.002325)
    assert usage.summary(policy())["budget"]["daily"]["remaining_usd"] == 0
    with pytest.raises(ProfileError, match="daily budget"):
        generate_once(usage, "gemini-4-hydrogen")
    assert usage.summary()["daily"][0]["requests"] == 1


def test_missing_price_and_usage_preserved_with_explicit_thresholds_off(tmp_path):
    usage = Usage(tmp_path, paid_authorized=True)
    assert generate_once(usage, "unpriced-model")["estimated_cost_usd"] is None
    with pytest.raises(ProfileError, match="unresolved cost"):
        generate_once(usage, "gemini-4-hydrogen", tokens=False)
    off = dict(paid_enabled=True, daily_usd=0, monthly_usd=0)
    assert generate_once(usage, "gemini-4-hydrogen", tokens=False, limits=off)["estimated_cost_usd"] is None
    usage.begin(date.today().isoformat(), "paid", "unpriced-model", off)
    rows = {row["model"]: row for row in usage.summary()["daily"]}
    assert rows["unpriced-model"]["unknown_cost_requests"] == 2
    assert rows["unpriced-model"]["total_tokens"] == 1110
    assert rows["gemini-4-hydrogen"]["unknown_cost_requests"] == 1


def test_historical_usage_is_readable_and_holds_are_ignored(tmp_path):
    usage = Usage(tmp_path, paid_authorized=True)
    with closing(usage.connect()) as db, db:
        db.execute("""INSERT INTO requests(day, profile, model, status, reserved_micro, cost_micro, total_tokens)
                   VALUES(?, 'paid', 'old-model', 'ok', 99999, 300, 42),
                         (?, 'paid', 'old-model', 'pending', 99999, NULL, NULL)""",
                   (date.today().isoformat(),) * 2)
    history, = usage.summary()["daily"]
    assert history["estimated_cost_usd"] == .0003 and history["total_tokens"] == 42
    assert history["unknown_cost_requests"] == 1
    with pytest.raises(ProfileError, match="pending"):
        generate_once(usage, "unpriced-model")
    # Verify the old hold column still has no effect once cost is known.
    usage.finish(2, "ok", {}, 200, 1.0)
    assert generate_once(usage, "unpriced-model")["estimated_cost_usd"] is None


def test_paid_disabled_default_does_not_switch_to_another_model(tmp_path, monkeypatch):
    calls = []
    svc, media, _ = fixture(tmp_path, report_caller(calls), monkeypatch, free_enabled=False, paid_enabled=True,
                            daily_usd=.1, monthly_usd=.1)
    svc.update_runtime_preferences(profile_analysis={"paid": {"gemini_video_model": "gemini-4-neon"}})
    first = svc.inspect_video(str(media), api_profile="paid", paid_authorized=True, video_fps=1)
    assert first["effective_analysis"]["gemini_video_model"] == "gemini-4-neon"
    current = svc.gemini_admin().policy
    svc.update_gemini_policy({**current, "disabled_models": ["gemini-4-neon"]})
    with pytest.raises(ProfileError, match="disabled"):
        svc.inspect_video(str(media), api_profile="paid", paid_authorized=True, video_fps=1)
    second = svc.inspect_video(str(media), api_profile="paid", paid_authorized=True, gemini_video_model="gemini-4-carbon", video_fps=1)
    assert second["effective_analysis"]["gemini_video_model"] == "gemini-4-carbon"


def test_usage_rejects_legacy_database_without_modifying_it(tmp_path):
    path = tmp_path / "gemini_usage.sqlite3"
    with closing(sqlite3.connect(tmp_path / "gemini_usage.sqlite3")) as db, db:
        db.execute("""CREATE TABLE requests(id INTEGER PRIMARY KEY, day TEXT NOT NULL, profile TEXT NOT NULL,
                    model TEXT NOT NULL, status TEXT NOT NULL, reserved_micro INTEGER NOT NULL, cost_micro INTEGER,
                    input_tokens INTEGER, output_tokens INTEGER, total_tokens INTEGER, elapsed REAL)""")
        db.execute("INSERT INTO requests VALUES(1, ?, 'paid', 'old', 'ok', 1000, 500, 10, 20, 30, 1)",
                   (date.today().isoformat(),))
    original = path.read_bytes()
    with pytest.raises(ProfileError, match="schema"):
        Usage(tmp_path).summary(policy())
    assert path.read_bytes() == original


def test_usage_opens_fresh_database_concurrently(tmp_path):
    def read_schema(_):
        with closing(Usage(tmp_path).connect()) as db:
            return (db.execute("PRAGMA user_version").fetchone()[0],
                    db.execute("PRAGMA journal_mode").fetchone()[0],
                    db.execute("SELECT count(*) FROM requests").fetchone()[0])

    with ThreadPoolExecutor(max_workers=8) as pool:
        assert list(pool.map(read_schema, range(16))) == [(1, "wal", 0)] * 16


def test_usage_rejects_an_unknown_version(tmp_path):
    path = tmp_path / "gemini_usage.sqlite3"
    with closing(sqlite3.connect(path)) as db:
        db.execute("PRAGMA user_version=999")
    original = path.read_bytes()
    with pytest.raises(ProfileError, match="schema"):
        Usage(tmp_path).connect()
    assert path.read_bytes() == original



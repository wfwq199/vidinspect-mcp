"""Focused regressions for scope telemetry, configuration and release rollback."""

import importlib.util
from contextlib import closing
import json
from pathlib import Path
import sqlite3
import sys
import tempfile
import unittest
import zipfile
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from video_manager.config import Config
from video_manager import __version__
from video_manager.history import aggregate, connect, rows_in_period, save_job
from video_manager.keys import parse_replacement
from video_manager.model_admin import save_profile_key


class ManagerTests(unittest.TestCase):
    def test_env_replacement_keeps_paid_key_and_other_settings(self):
        original = (b"# preserve\r\n export GEMINI_API_KEY_FREE = 'old'\r\nOTHER=value\r\n"
                    b"GEMINI_API_KEY_FREE=last\r\nGEMINI_API_KEY_PAID=paid\r\n")
        changed = parse_replacement(original, "new", variable="GEMINI_API_KEY_FREE")
        self.assertEqual(changed, b"# preserve\r\nGEMINI_API_KEY_FREE=new\r\nOTHER=value\r\n"
                                  b"GEMINI_API_KEY_FREE=new\r\nGEMINI_API_KEY_PAID=paid\r\n")

    def test_saving_paid_key_preserves_free_key_and_creates_backup(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            directory = Path(tmp)
            config_file = directory / "manager.json"
            config_file.write_text(json.dumps({"project": tmp}), encoding="utf-8")
            config = Config.load(config_file)
            original = b"GEMINI_API_KEY_FREE=free-fixture\nOTHER=unchanged\n"
            config.env_file.write_bytes(original)
            with patch("video_manager.model_admin.test_profile_key"):
                save_profile_key(config, "paid", "paid-fixture")
            self.assertEqual(config.env_file.read_bytes(), original + b"GEMINI_API_KEY_PAID=paid-fixture\n")
            self.assertEqual(list((directory / ".manager-backups").glob("*.bak"))[0].read_bytes(),
                             original)

    def test_history_aggregates_request_usage(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            report = {"mode": "Balanced", "fps": 8, "scope": [0.5, 2.5], "segments": [{}, {}], "cache_hits": 1,
                      "requests": [{"fps": 8, "offsets": ["0.5s", "2.5s"], "tokens": {"totalTokenCount": 125}}]}
            save_job(Path(tmp), report)
            results = aggregate(rows_in_period(Path(tmp), "今天"))
            self.assertEqual((results["requests"], results["tokens"], results["cache_rate"]), (1, 125, 0.5))

    def test_history_aggregates_missing_duration_in_versioned_database(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            data_dir = Path(tmp)
            save_job(data_dir, {})
            results = aggregate(rows_in_period(data_dir, "今天"))
            self.assertEqual((results["videos"], results["duration"]), (1, 0))
            with closing(connect(data_dir)) as db:
                self.assertEqual(db.execute("PRAGMA user_version").fetchone()[0], 1)
                self.assertEqual(db.execute("PRAGMA journal_mode").fetchone()[0], "wal")

    def test_history_leaves_existing_unversioned_schema_unchanged(self):
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            data_dir = Path(tmp)
            path = data_dir / "usage.sqlite3"
            db = sqlite3.connect(path)
            db.execute("CREATE TABLE jobs (id INTEGER PRIMARY KEY)")
            db.close()
            original = path.read_bytes()
            with self.assertRaisesRegex(sqlite3.DatabaseError, "schema"), closing(connect(data_dir)):
                pass
            self.assertEqual(path.read_bytes(), original)

    def test_package_validation_and_restore_preserve_user_files(self):
        spec = importlib.util.spec_from_file_location("release_test", ROOT / "scripts" / "release.py")
        release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release)
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            root = Path(tmp).resolve()
            (root / "manager.json").write_text('{"unique":true}', encoding="utf-8")
            old = {"manager.py": b"original", "backend_worker.py": b"worker",
                   "src/video_manager/__init__.py": b"existing"}
            new = {**old, "manager.py": b"updated", "src/video_manager/new.py": b"new"}
            release.replace_managed(root, old, {})
            notes = {name: b"private-note" for name in release.LEGACY_DOCS}
            for name, data in notes.items():
                (root / name).write_bytes(data)
            self.assertEqual(release.managed_files(root), old)
            legacy = root / "previous.zip"
            release.write_zip(legacy, {**old, **notes})
            with self.assertRaises(ValueError):
                release.verify_zip(legacy, release.sha256(legacy))
            self.assertEqual(release.verify_zip(legacy, release.sha256(legacy), rollback=True), old)
            backup, checksum = release.snapshot(root, release.managed_files(root))
            release.replace_managed(root, new, old)
            self.assertEqual(release.managed_files(root), new)
            release.replace_managed(root, release.verify_zip(backup, checksum), new)
            self.assertEqual(release.managed_files(root), old)
            self.assertIn("unique", (root / "manager.json").read_text(encoding="utf-8"))
            with self.assertRaises(ValueError):
                release.verify_zip(backup, "0" * 64)

    def test_package_names_use_version_metadata(self):
        spec = importlib.util.spec_from_file_location("release_test", ROOT / "scripts" / "release.py")
        release = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(release)
        with tempfile.TemporaryDirectory(dir=ROOT) as tmp:
            root = Path(tmp).resolve()
            release.replace_managed(root, {"manager.py": b"manager", "backend_worker.py": b"worker",
                                         "src/video_manager/__init__.py": b"version",
                                         "LICENSE": (ROOT / "LICENSE").read_bytes()}, {})
            with patch.object(release, "ROOT", root):
                release.build()
            self.assertEqual({path.name for path in (root / "dist").glob("*.zip")},
                             {f"VidInspect-MCP-Manager-V{__version__}-{kind}.zip" for kind in ("Setup", "Source")})
            for bundle in (root / "dist").glob("*.zip"):
                with zipfile.ZipFile(bundle) as archive:
                    self.assertEqual(archive.read("LICENSE"), (ROOT / "LICENSE").read_bytes())

def test_candidate_default_config_uses_sibling_project(tmp_path):
    config = Config.load(tmp_path / "manager" / "manager.json")
    assert config.project == tmp_path / "mcp"
    assert config.public_base_url == "https://video.example.com"

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import sys
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from video_manager.keys import normalize_api_key
from video_manager.operations import OperationError


class ManagerKeyFormatTests(TestCase):
    def test_authorization_key_and_whitespace(self):
        self.assertEqual(normalize_api_key("  AQ.example-auth_key  "), "AQ.example-auth_key")
        self.assertEqual(normalize_api_key(" short "), "short")
        self.assertEqual(normalize_api_key("generic+keywith=punctuation"), "generic+keywith=punctuation")

    def test_rejects_empty_multiline_and_control_characters(self):
        for bad in ("", " ", " AQ.long-enough\n", "AQ.long-enough\u2028",
                    "AQ.long key", "AQ.long\x00key", "AQ.long\x1bkey"):
            with self.subTest(shape=len(bad)), self.assertRaises(OperationError):
                normalize_api_key(bad)

    def test_managed_save_restores_existing_dotenv_on_readback_failure(self):
        from video_manager.model_admin import save_profile_key
        with TemporaryDirectory() as temporary:
            project = Path(temporary)
            env = project / ".env"
            previous = b"EXISTING=old\n"
            env.write_bytes(previous)
            config = SimpleNamespace(project=project, env_file=env)
            with patch("video_manager.model_admin.test_profile_key"), patch(
                    "video_mcp.config.load_dotenv_file", side_effect=[{}, {}]):
                with self.assertRaisesRegex(OperationError, "无法保存"):
                    save_profile_key(config, "free", "AQ.test-value")
            self.assertEqual(env.read_bytes(), previous)
            backups = list((project / ".manager-backups").glob("dotenv-*.bak"))
            self.assertEqual(len(backups), 1)
            self.assertEqual(backups[0].read_bytes(), previous)

    def test_one_protected_fallback_and_untouched_legacy_backup(self):
        import win32security as security
        from video_manager.model_admin import save_profile_key

        def acl(path):
            sd = security.GetFileSecurity(str(path), security.DACL_SECURITY_INFORMATION)
            if path.suffix == ".bak":
                self.assertTrue(sd.GetSecurityDescriptorControl()[0] & security.SE_DACL_PROTECTED)
            dacl = sd.GetSecurityDescriptorDacl()
            return [dacl.GetAce(i) for i in range(dacl.GetAceCount())]

        with TemporaryDirectory() as temporary, patch("video_manager.model_admin.test_profile_key"):
            project = Path(temporary)
            env = project / ".env"
            config = SimpleNamespace(project=project, env_file=env)
            folder = project / ".manager-backups"
            folder.mkdir()
            legacy = folder / "dotenv-20200101-010101.bak"
            legacy.write_bytes(b"untouched")
            env.write_bytes(b"GEMINI_API_KEY_FREE=old\nOTHER=keep\n")
            original = acl(env)
            fallback = folder / "dotenv-previous.bak"
            for key in ("first", "second", "third"):
                previous = env.read_bytes()
                save_profile_key(config, "free", key)
                self.assertEqual(fallback.read_bytes(), previous)
                self.assertEqual(acl(fallback), original)
                self.assertEqual(acl(env), original)
            save_profile_key(config, "free", "third")
            self.assertEqual(fallback.read_bytes(), previous)
            self.assertEqual(legacy.read_bytes(), b"untouched")
            self.assertEqual(set(folder.glob("*.bak")), {legacy, fallback})
            with patch("win32security.SetNamedSecurityInfo", side_effect=OSError("ACL failure")):
                with self.assertRaises(OSError):
                    save_profile_key(config, "free", "fourth")
            self.assertEqual(fallback.read_bytes(), previous)
            self.assertIn(b"=third", env.read_bytes())
            self.assertEqual(set(folder.iterdir()), {legacy, fallback, folder / "dotenv.lock"})

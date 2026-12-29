from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch
import os
import subprocess
import sys

import pytest
from types import SimpleNamespace

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from video_mcp import windows_config as keys
from video_manager.keys import normalize_api_key
from video_manager.operations import OperationError


@pytest.fixture
def project(tmp_path, monkeypatch):
    from video_manager import model_admin
    monkeypatch.delenv("GEMINI_API_KEY_FREE", raising=False)
    monkeypatch.delenv("GEMINI_API_KEY_PAID", raising=False)
    config = SimpleNamespace(project=tmp_path, env_file=tmp_path / ".env")
    with patch.object(model_admin, "test_profile_key") as verify:
        yield config, verify


@pytest.mark.parametrize("profile", ["free", "paid"])
@pytest.mark.parametrize("duplicate", [False, True])
def test_profile_update_matches_runtime_across_windows_restart(project, profile, duplicate):
    from video_mcp.config import PROFILE_KEYS, Settings
    from video_manager.model_admin import save_profile_key

    config, verify = project
    name = PROFILE_KEYS[profile]
    other = "paid" if profile == "free" else "free"
    suffix = f"{name}=stale\r\n" if duplicate else ""
    prefix = f"\ufeff# untouched\r\n{PROFILE_KEYS[other].lower()}='other'\r\n"
    original = (prefix + f"export {name.lower()} = 'old'\r\n" + suffix).encode()
    env = config.env_file
    env.write_bytes(original)
    live = Settings.from_env([env])
    assert live.gemini_keys()[profile] == "old" and name not in os.environ
    save_profile_key(config, profile, "changed")
    verify.assert_called_once()
    assert live.gemini_keys() == {profile: "changed", other: "other"}
    assert name not in os.environ
    updated = env.read_bytes()
    assert updated.startswith(prefix.encode()) and name.lower().encode() in updated
    assert updated.count(b"changed") == 1 + duplicate and updated.count(b"\r\n") == 3 + duplicate
    assert b"old" not in updated and b"stale" not in updated
    check = ("from video_mcp.config import Settings; "
             f"assert Settings.from_env().gemini_keys() == {live.gemini_keys()!r}")
    subprocess.run([sys.executable, "-B", "-c", check], cwd=config.project, check=True)
    with patch("video_manager.model_admin.atomic_bytes") as write:
        save_profile_key(config, profile, "changed")
        write.assert_not_called()
    assert (config.project / ".manager-backups/dotenv-previous.bak").read_bytes() == original


@pytest.mark.parametrize("conflict", ["process", "other_process", "other_file"])
def test_profile_conflict_does_not_verify_or_modify_credentials(project, monkeypatch, conflict):
    from video_manager.model_admin import save_profile_key

    config, verify = project
    original = b"gemini_api_key_free=old\ngEmInI_ApI_kEy_PaId=other\n"
    if conflict == "process":
        monkeypatch.setenv("gemini_api_key_free", "override")
    elif conflict == "other_process":
        monkeypatch.setenv("gemini_api_key_paid", "new-value")
    else:
        original = original.replace(b"other", b"new-value")
    config.env_file.write_bytes(original)
    with pytest.raises(OperationError) as error:
        save_profile_key(config, "free", "new-value")
    assert all(token not in str(error.value) for token in ("new-value", "override", "old"))
    assert config.env_file.read_bytes() == original and not list(config.project.rglob("*.bak"))
    verify.assert_not_called()


@pytest.mark.parametrize("initial", [None, b"gemini_api_key_free=old\n"])
def test_profile_never_overwrites_changes_during_verification(project, initial):
    from video_manager.model_admin import save_profile_key

    config, verify = project
    if initial is not None:
        config.env_file.write_bytes(initial)
    concurrent = b"GEMINI_API_KEY_FREE=peer\nOTHER=keep\n"
    verify.side_effect = lambda _: config.env_file.write_bytes(concurrent)
    with pytest.raises(OperationError, match="更新"):
        save_profile_key(config, "free", "new-fixture")
    assert config.env_file.read_bytes() == concurrent and not list(config.project.rglob("*.bak"))


def test_profile_lock_is_shared_with_setup(project):
    from video_manager.model_admin import save_profile_key
    from video_mcp.cache import file_lock

    config, _ = project
    config.env_file.write_bytes(b"gemini_api_key_free=old\n")
    with file_lock(config.project / ".manager-backups/dotenv.lock"):
        with pytest.raises(OperationError, match="另一个程序"):
            save_profile_key(config, "free", "new-value")
    assert config.env_file.read_bytes() == b"gemini_api_key_free=old\n"
    save_profile_key(config, "free", "new-value")
    assert config.env_file.read_bytes() == b"gemini_api_key_free=new-value\n"


def test_profile_first_create_cannot_clobber_a_new_file(project, monkeypatch):
    from video_manager.model_admin import save_profile_key

    config, _ = project
    original = Path.rename
    other = b"OTHER=independent-writer\n"

    def first_create(self, target):
        assert target == config.env_file
        target.write_bytes(other)
        return original(self, target)

    monkeypatch.setattr(Path, "rename", first_create)
    with pytest.raises(OperationError, match="无法保存"):
        save_profile_key(config, "paid", "new-value")
    assert config.env_file.read_bytes() == other
    assert not list(config.project.glob("..env.*"))


def test_profile_readback_uses_project_even_under_equal_process_override(project, monkeypatch):
    from video_manager.model_admin import save_profile_key
    from video_mcp.config import Settings

    config, _ = project
    monkeypatch.setenv("GEMINI_API_KEY_FREE", "new-value")
    original = b"Gemini_Api_Key_Free=old\n"
    config.env_file.write_bytes(original)
    with patch("video_mcp.config.load_dotenv_file", return_value={}):
        with pytest.raises(OperationError, match="无法保存"):
            save_profile_key(config, "free", "new-value")
    assert config.env_file.read_bytes() == original
    save_profile_key(config, "free", "new-value")
    monkeypatch.delenv("GEMINI_API_KEY_FREE")
    assert Settings.from_env([config.env_file]).gemini_keys() == {"free": "new-value"}


@pytest.mark.parametrize("profile", ["free", "paid"])
@pytest.mark.parametrize("case", ["shadow", "mixed", "empty", "effective", "override"])
def test_other_profile_conflict_uses_the_effective_value(project, monkeypatch, profile, case):
    from video_manager.model_admin import save_profile_key
    from video_mcp.config import Settings, PROFILE_KEYS

    config, verify = project
    other = "paid" if profile == "free" else "free"
    name = PROFILE_KEYS[other]
    rows = {
        "shadow": [(name, "desired"), (name, "active")],
        "mixed": [(name.lower(), "active"), (name, "desired")],
        "empty": [(name, "desired"), (name, ""), (name.lower(), "active")],
        "effective": [(name, "old"), (name, "desired")],
        "override": [(name, "desired"), (name, "active")],
    }[case]
    keep = ("\ufeff# retain spelling\r\n" + "".join(f"export {k}='{v}'\r\n" for k, v in rows)).encode()
    original = keep + f"{PROFILE_KEYS[profile].lower()}=original\r\n".encode()
    config.env_file.write_bytes(original)
    if case == "override":
        monkeypatch.setenv(name.lower(), "desired")
    live = Settings.from_env([config.env_file])
    if case in ("effective", "override"):
        assert live.gemini_keys()[other] == "desired"
        with pytest.raises(OperationError, match="独立项目"):
            save_profile_key(config, profile, "desired")
        verify.assert_not_called()
        assert config.env_file.read_bytes() == original
        return
    assert live.gemini_keys()[other] == "active"
    save_profile_key(config, profile, "desired")
    verify.assert_called_once()
    assert config.env_file.read_bytes() == keep + f"{PROFILE_KEYS[profile].lower()}=desired\r\n".encode()
    assert live.gemini_keys() == {other: "active", profile: "desired"}
    subprocess.run([sys.executable, "-B", "-c", "from video_mcp.config import Settings; "
                    f"assert Settings.from_env().gemini_keys() == {live.gemini_keys()!r}"],
                   cwd=config.project, check=True)


@pytest.mark.parametrize("change", ["unrelated", "target", "deleted", "rollback"])
def test_noncooperating_edits_during_staging_are_preserved(project, monkeypatch, change):
    from video_manager import model_admin

    config, verify = project
    path = config.env_file
    old = b"GEMINI_API_KEY_FREE=original\r\n"
    path.write_bytes(old)
    peer = old + b"KEEP=1\r\n" if change == "unrelated" else b"GEMINI_API_KEY_FREE=external\r\n"
    flush = os.fsync
    staged = []
    if change == "rollback":
        monkeypatch.setattr("video_mcp.config.project_profile_keys", lambda _: {})

    def intervene(fd):
        flush(fd)
        if list(config.project.glob("..env.*")):
            staged.append(True)
            if len(staged) == (2 if change == "rollback" else 1):
                if change == "deleted":
                    path.unlink()
                else:
                    path.write_bytes(peer)

    monkeypatch.setattr(keys.os, "fsync", intervene)
    with pytest.raises(OperationError, match="保留外部更改") as err:
        model_admin.save_profile_key(config, "free", "desired")
    verify.assert_called_once()
    assert not any(word in str(err.value) for word in ("original", "external", "desired", str(config.project)))
    assert len(staged) == (2 if change == "rollback" else 1)
    assert not path.exists() if change == "deleted" else path.read_bytes() == peer
    assert (config.project / ".manager-backups/dotenv-previous.bak").read_bytes() == old
    assert not list(config.project.glob("..env.*"))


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
            # Windows may label an effective ACE as inherited after replacement.
            rights = [(kind, flags & ~security.INHERITED_ACE, mask, security.ConvertSidToStringSid(sid))
                      for (kind, flags), mask, sid in (dacl.GetAce(i) for i in range(dacl.GetAceCount()))]
            # Ignore duplicate grants only for allow-only ACLs. Keep mixed ACLs in full order.
            if all(entry[0] == security.ACCESS_ALLOWED_ACE_TYPE for entry in rights):
                rights = list(dict.fromkeys(rights))
            return rights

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


@pytest.mark.parametrize("operation", ["write", "replace", "delete", "rollback", "created", "twice"])
def test_external_writer_at_actual_commit_boundary(project, monkeypatch, operation):
    """Pause *after* the last snapshot. A different Python process changes the live file."""
    from video_manager import model_admin

    config, verify = project
    path = config.env_file
    original = b"GEMINI_API_KEY_FREE=old\r\nKEEP=1\r\n"
    peer = b"GEMINI_API_KEY_FREE=external\r\nKEEP=2\r\n"
    later = b"GEMINI_API_KEY_FREE=later\r\nKEEP=3\r\n"
    if operation != "created":
        path.write_bytes(original)
    if operation in ("rollback", "created"):
        monkeypatch.setattr("video_mcp.config.project_profile_keys", lambda _: {})

    def writer(action):
        subprocess.run([sys.executable, "-B", "-c", "from pathlib import Path; p=Path('.env'); " + action],
                       check=True, cwd=config.project)
        edits.append(path.read_bytes() if path.exists() else None)

    edits = []
    real_replace = keys.win32file.ReplaceFile
    real_open = keys.win32file.CreateFile
    replacements = []

    def replace_file(stage, destination, saved, flags):
        assert Path(destination) == path
        replacements.append(True)
        if len(replacements) != 1 + (operation == "rollback"):
            return real_replace(stage, destination, saved, flags)
        if operation == "delete":
            writer("p.unlink()")
        elif operation == "replace":
            writer(f"q=Path('from-editor'); q.write_bytes({peer!r}); q.replace(p)")
        else:
            writer(f"p.write_bytes({peer!r})")
        result = real_replace(stage, destination, saved, flags)
        if operation == "twice":
            writer(f"p.write_bytes({later!r})")
        return result

    def open_file(name, *args):
        if operation == "created" and Path(name) == path:
            writer(f"p.write_bytes({peer!r})")
        return real_open(name, *args)

    monkeypatch.setattr(keys.win32file, "ReplaceFile", replace_file)
    monkeypatch.setattr(keys.win32file, "CreateFile", open_file)
    with pytest.raises(OperationError) as error:
        model_admin.save_profile_key(config, "free", "desired")
    assert all(value not in str(error.value) for value in ("desired", "external", str(config.project)))
    verify.assert_called_once()
    retained = list((config.project / ".manager-backups").glob("dotenv-conflict-*.bak"))
    if operation == "delete":
        assert edits == [None] and not path.exists()
    elif operation == "twice":
        assert edits == [peer, later] and path.read_bytes() == later
        assert len(retained) == 1 and retained[0].read_bytes() == peer and retained[0].name in str(error.value)
    else:
        assert edits == [peer] and path.read_bytes() == peer
    if operation != "twice":
        assert not retained
    assert not list(config.project.glob("..env.*"))


def test_first_creation_rollback_uses_the_checked_handle(project, monkeypatch):
    from video_manager import model_admin

    config, verify = project
    monkeypatch.setattr("video_mcp.config.project_profile_keys", lambda _: {})
    old = keys.win32file.SetFileInformationByHandle
    locked = []

    def delete(handle, info, value):
        with pytest.raises(PermissionError):
            config.env_file.write_bytes(b"late edit")
        with pytest.raises(PermissionError):
            config.env_file.unlink()
        locked.append(True)
        return old(handle, info, value)

    monkeypatch.setattr(keys.win32file, "SetFileInformationByHandle", delete)
    with pytest.raises(OperationError, match="无法保存"):
        model_admin.save_profile_key(config, "free", "desired")
    assert locked == [True] and not config.env_file.exists()
    verify.assert_called_once()


def test_acl_failure_restores_displaced_configuration(project, monkeypatch):
    from video_manager import model_admin

    config, verify = project
    old = b"GEMINI_API_KEY_FREE=original\r\nKEEP=1"
    config.env_file.write_bytes(old)
    from video_mcp.media_storage import secure_staged_file
    secure_staged_file(config.env_file)

    def fail(*args):
        raise PermissionError("cannot preserve DACL")

    monkeypatch.setattr(keys.security, "SetSecurityInfo", fail)
    with pytest.raises(OperationError, match="已恢复原配置"):
        model_admin.save_profile_key(config, "free", "desired")
    verify.assert_called_once()
    assert config.env_file.read_bytes() == old
    assert not list((config.project / ".manager-backups").glob("dotenv-conflict-*.bak"))
    assert not list(config.project.glob("..env.*"))


def test_another_save_during_conflict_recovery_never_overwrites_the_new_editor_file(project, monkeypatch):
    from video_manager import model_admin

    config, verify = project
    path = config.env_file
    original, peer, latest = b"ORIGINAL=1", b"PEER=2", b"LATEST=3"
    path.write_bytes(original)
    commit, restore = keys.win32file.ReplaceFile, Path.rename

    def edited(stage, target, displaced, flags):
        path.write_bytes(peer)
        return commit(stage, target, displaced, flags)

    def recreate(self, target):
        if target == path and self.name.startswith("dotenv-conflict-"):
            assert not path.exists()
            path.write_bytes(latest)
        return restore(self, target)

    monkeypatch.setattr(keys.win32file, "ReplaceFile", edited)
    monkeypatch.setattr(Path, "rename", recreate)
    with pytest.raises(OperationError, match="dotenv-conflict-") as error:
        model_admin.save_profile_key(config, "free", "desired")
    verify.assert_called_once()
    assert path.read_bytes() == latest
    kept, = (config.project / ".manager-backups").glob("dotenv-conflict-*.bak")
    assert kept.read_bytes() == peer and kept.name in str(error.value)
    assert (kept.parent / "dotenv-previous.bak").read_bytes() == original
    assert not list(config.project.glob("..env.*"))


@pytest.mark.parametrize("when", ["save", "after", "rollback", "created"])
def test_identical_bytes_from_a_different_editor_file_are_preserved(project, monkeypatch, when):
    from video_manager import model_admin

    config, verify = project
    path = config.env_file
    if when != "created":
        path.write_bytes(b"GEMINI_API_KEY_FREE=initial\r\n")
    if when in ("rollback", "created"):
        monkeypatch.setattr("video_mcp.config.project_profile_keys", lambda _: {})
    commits = []
    peer = []
    original_open = keys.win32file.CreateFile
    original_swap = keys.win32file.ReplaceFile

    def editor():
        prior = keys.file_version(path)
        subprocess.run([sys.executable, "-B", "-c",
                        "from pathlib import Path; p=Path('.env'); q=Path('editor-save'); "
                        "q.write_bytes(p.read_bytes()); q.replace(p)"], cwd=config.project, check=True)
        updated = keys.file_version(path)
        assert updated.identity != prior.identity and updated.data == prior.data
        peer.append(updated)

    def swap(stage, target, displaced, flags):
        commits.append(True)
        if (when == "save" and len(commits) == 1) or (when == "rollback" and len(commits) == 2):
            editor()
        result = original_swap(stage, target, displaced, flags)
        if when == "after":
            editor()
        return result

    def opening(name, *args):
        if when == "created" and Path(name) == path and not peer:
            editor()
        return original_open(name, *args)

    monkeypatch.setattr(keys.win32file, "ReplaceFile", swap)
    monkeypatch.setattr(keys.win32file, "CreateFile", opening)
    with pytest.raises(OperationError):
        model_admin.save_profile_key(config, "free", "desired")
    assert len(peer) == 1 and keys.file_version(path) == peer[0]
    assert not list(config.project.glob("..env.*"))
    verify.assert_called_once()

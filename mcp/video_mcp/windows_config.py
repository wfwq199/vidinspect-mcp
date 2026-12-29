"""Commit a Windows .env edit against the bytes and file actually displaced."""

from __future__ import annotations

import msvcrt
import os
import tempfile
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from uuid import uuid4

import pywintypes
import win32con
import win32file
import win32security as security


class ConfigWriteError(ValueError):
    """The project configuration could not be committed safely."""


_CHANGED = ".env 已在保存期间更新。已保留外部更改，请刷新后再试。"


@dataclass(frozen=True, repr=False)
class FileVersion:
    data: bytes
    identity: tuple[int, int, int]


def _file_id(handle):
    # BY_HANDLE_FILE_INFORMATION gives the volume and both halves of the file index.
    info = win32file.GetFileInformationByHandle(handle)
    if info[0] & win32con.FILE_ATTRIBUTE_REPARSE_POINT:
        raise ConfigWriteError("配置文件已被链接替换，已停止操作。")
    return info[4], info[8], info[9]


def file_version(path: Path) -> FileVersion | None:
    try:
        with path.open("rb") as stream:
            return FileVersion(stream.read(), _file_id(msvcrt.get_osfhandle(stream.fileno())))
    except FileNotFoundError:
        return None


@contextmanager
def _version(path: Path, expected: FileVersion, *, access=0):
    """Compare and act through the same handle, excluding writes and renames until close."""
    handle = win32file.CreateFile(
        str(path), win32con.GENERIC_READ | win32con.DELETE | access, win32con.FILE_SHARE_READ,
        None, win32con.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
    )
    try:
        matches = (_file_id(handle) == expected.identity
                   and win32file.ReadFile(handle, len(expected.data) + 1)[1] == expected.data)
        yield handle if matches else None
    finally:
        handle.Close()


def discard_exact(path: Path, expected: FileVersion) -> None:
    """Rollback of first creation cannot unlink another editor's version."""
    try:
        with _version(path, expected) as created:
            if created is None:
                raise ConfigWriteError(_CHANGED)
            win32file.SetFileInformationByHandle(created, win32file.FileDispositionInfo, True)
    except pywintypes.error:
        raise ConfigWriteError("回退时配置已移除或被占用，已停止操作。") from None


def _replace_checked(stage: Path, path: Path, expected: FileVersion, new: FileVersion, permissions) -> None:
    """ReplaceFile captures the actual displaced file even for a last-moment editor save."""

    displaced = path.parent / ".manager-backups" / f"dotenv-conflict-{uuid4().hex}.bak"
    retained = f"配置发生冲突。请检查 .env 和 .manager-backups/{displaced.name} 中保留的版本。"
    if file_version(path) != expected:
        raise ConfigWriteError(_CHANGED)
    try:
        win32file.ReplaceFile(str(stage), str(path), str(displaced), 0)
    except pywintypes.error as exc:
        if displaced.exists():
            raise ConfigWriteError(retained) from None
        if exc.winerror in (2, 3, 32, 33):
            raise ConfigWriteError(_CHANGED) from None
        raise ConfigWriteError("无法替换 .env，请检查配置权限。") from None

    failure = _CHANGED
    try:
        with _version(path, new, access=win32con.WRITE_DAC) as current:
            if current is None:
                raise ConfigWriteError(retained)
            with _version(displaced, expected) as old:
                if old is not None:
                    # Restore the original DACL and inheritance after ReplaceFile.
                    try:
                        if permissions.GetSecurityDescriptorControl()[0] & security.SE_DACL_PROTECTED:
                            flags = security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION
                            acl = permissions.GetSecurityDescriptorDacl()
                            security.SetSecurityInfo(current, security.SE_FILE_OBJECT, flags, None, None, acl, None)
                    except (OSError, pywintypes.error):
                        failure = "无法保留 .env 权限，已恢复原配置。请检查目录权限。"
                    else:
                        win32file.SetFileInformationByHandle(old, win32file.FileDispositionInfo, True)
                        return
            win32file.SetFileInformationByHandle(current, win32file.FileDispositionInfo, True)
        # Only the file we installed was removed. A further writer takes priority.
        displaced.rename(path)
    except (OSError, pywintypes.error):
        raise ConfigWriteError(retained) from None
    raise ConfigWriteError(failure)


def atomic_bytes(path: Path, data: bytes, *, permissions_from: Path | None = None,
                 expected: FileVersion | None = None) -> FileVersion:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    stage = Path(stream.name)
    try:
        if permissions_from is None:
            from .media_storage import secure_staged_file
            stream.close()
            secure_staged_file(stage)
            stream = stage.open("wb")
        with stream:
            if permissions_from is not None:
                # Restrict the empty staging file before it contains credentials.
                info = security.DACL_SECURITY_INFORMATION
                permissions = security.GetFileSecurity(str(permissions_from), info)
                acl = permissions.GetSecurityDescriptorDacl()
                security.SetNamedSecurityInfo(str(stage), security.SE_FILE_OBJECT,
                                              info | security.PROTECTED_DACL_SECURITY_INFORMATION,
                                              None, None, acl, None)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
            new = FileVersion(data, _file_id(msvcrt.get_osfhandle(stream.fileno())))
        if permissions_from is None:
            # First save must not replace a file created while the key was being staged.
            stage.rename(path)  # Windows fails if the target exists.
        elif expected is None:
            stage.replace(path)  # The Manager owns its single routine backup.
        else:
            _replace_checked(stage, path, expected, new, permissions)
        return new
    finally:
        stage.unlink(missing_ok=True)

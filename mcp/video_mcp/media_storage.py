"""Local staging for downloads and uploads. Never change an existing cache entry's ACL."""
from contextlib import contextmanager
import json
import os
from pathlib import Path
import stat
import sys
from tempfile import TemporaryDirectory
from time import sleep

from .tool_diagnostics import failure_id


class MediaCacheAccessDenied(PermissionError):
    video_stage = "media_cache"

    def __init__(self, reason="access", error=None):
        super().__init__("The video cache is not accessible to this process.")
        self.busy = getattr(error, "winerror", None) in (32, 33)
        _log_failure(reason, error, failure_id(self))


def _log_failure(reason, error, diagnostic_id=None):
    # No file names, URLs or raw exception messages.
    event = dict(diagnostic_id=diagnostic_id, stage="media_cache", reason=reason,
                 winerror=getattr(error, "winerror", None), errno=getattr(error, "errno", None))
    try:
        print("VIDEO_CACHE_DIAGNOSTIC " + json.dumps(event), file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def _local_io(action, *, rename=False):
    """Retry only a single local operation. Error 5 can be transient on Windows rename."""
    if os.name != "nt":
        return action()
    import pywintypes

    for delay in (0.02, 0.05, 0.1):
        try:
            return action()
        except (OSError, pywintypes.error) as exc:
            code = getattr(exc, "winerror", None)
            if code not in (32, 33) and not (rename and code == 5):
                raise
            sleep(delay)
    return action()


@contextmanager
def staging_directory(parent, prefix=None):
    scratch = TemporaryDirectory(dir=parent, prefix=prefix)
    try:
        yield scratch.name
    finally:
        # A blocked cleanup must not mask the original failure or undo a committed upload.
        try:
            _local_io(scratch.cleanup)
        except OSError as exc:
            _log_failure("cleanup", exc)


def publish_file(source: Path, target: Path) -> Path:
    try:
        return _local_io(lambda: source.replace(target), rename=True)
    except PermissionError as exc:
        raise MediaCacheAccessDenied("rename", exc) from None


def remove_partial(path: Path):
    try:
        _local_io(lambda: path.unlink(missing_ok=True))
    except OSError as exc:
        _log_failure("rollback", exc)


def secure_staged_file(path: Path) -> None:
    """Validate the new file before publication and pin its Windows user, not its owner."""
    if os.name != "nt":
        try:
            info = path.lstat()
        except PermissionError as exc:
            raise MediaCacheAccessDenied("staging", exc) from None
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise MediaCacheAccessDenied("unsafe_file")
        return

    import pywintypes
    import win32api
    import win32con
    import win32file
    import win32security as security

    reason = "account"
    try:
        token = security.OpenProcessToken(win32api.GetCurrentProcess(), win32con.TOKEN_QUERY)
        try:
            user = security.GetTokenInformation(token, security.TokenUser)[0]
        finally:
            token.Close()
        acl = security.ACL()
        system = security.CreateWellKnownSid(security.WinLocalSystemSid)
        admins = security.CreateWellKnownSid(security.WinBuiltinAdministratorsSid)
        for sid in ([user] if user not in (system, admins) else []) + [system, admins]:
            acl.AddAccessAllowedAce(security.ACL_REVISION, win32file.FILE_ALL_ACCESS, sid)
        reason = "open_staged"
        handle = _local_io(lambda: win32file.CreateFile(
            str(path), win32con.WRITE_DAC | win32file.FILE_GENERIC_READ, win32con.FILE_SHARE_READ, None,
            win32con.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
        ))
        try:
            info = win32file.GetFileInformationByHandle(handle)
            attributes, links = info[0], info[7]
            if attributes & (win32con.FILE_ATTRIBUTE_REPARSE_POINT | win32con.FILE_ATTRIBUTE_DIRECTORY) or links != 1:
                raise MediaCacheAccessDenied("unsafe_file")
            reason = "set_permissions"
            security.SetSecurityInfo(
                handle, security.SE_FILE_OBJECT,
                security.DACL_SECURITY_INFORMATION | security.PROTECTED_DACL_SECURITY_INFORMATION,
                None, None, acl, None,
            )
        finally:
            handle.Close()
    except pywintypes.error as exc:
        raise MediaCacheAccessDenied(reason, exc) from None


def readable_media(path: Path) -> bool:
    """Check access even for empty files."""
    return bool(read_media_bytes(path, 1))


def read_media_bytes(path: Path, count: int) -> bytes:
    """Use the same native sharing and reparse-point checks for cached media and proofs."""
    if os.name != "nt":
        with path.open("rb") as stream:
            return stream.read(count)

    import pywintypes
    import win32con
    import win32file

    try:
        handle = _local_io(lambda: win32file.CreateFile(
            str(path), win32file.FILE_GENERIC_READ, win32con.FILE_SHARE_READ, None,
            win32con.OPEN_EXISTING, win32file.FILE_FLAG_OPEN_REPARSE_POINT, None,
        ))
        try:
            info = win32file.GetFileInformationByHandle(handle)
            if info[0] & (win32con.FILE_ATTRIBUTE_REPARSE_POINT | win32con.FILE_ATTRIBUTE_DIRECTORY):
                raise MediaCacheAccessDenied("unsafe_file")
            return win32file.ReadFile(handle, count)[1]
        finally:
            handle.Close()
    except pywintypes.error as exc:
        if exc.winerror in (2, 3):
            raise FileNotFoundError() from None
        raise MediaCacheAccessDenied("read", exc) from None

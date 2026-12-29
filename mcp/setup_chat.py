"""Opt a dedicated working directory into Chat delivery. Does not open a listener or tunnel."""
import argparse
from getpass import getpass
import os
from pathlib import Path
import shutil

from tempfile import NamedTemporaryFile

from video_mcp.cache import file_lock
from video_mcp.config import Settings, apply_project_defaults, dotenv_entries, environment_key, use_project_settings
from video_mcp.native_delivery import https_origin

if os.name == "nt":
    from video_mcp.windows_config import atomic_bytes, file_version as dotenv_snapshot
else:
    from video_mcp.config import dotenv_snapshot


ORIGIN = "VIDEO_MCP_PUBLIC_BASE_URL"
MODE = "VIDEO_MCP_CHATGPT_DELIVERY"
PASSCODE = "VIDEO_MCP_OAUTH_PASSCODE"


def _commit(path, before, data):
    # Same writer lock as Manager. Prepare the entire replacement before changing .env.
    with file_lock(path.parent / ".manager-backups" / "dotenv.lock"):
        if os.name == "nt":
            try:
                atomic_bytes(path, data, permissions_from=path if before else None, expected=before)
            except FileExistsError:
                raise ValueError("Project configuration changed during setup. Run setup again.") from None
            return
        with NamedTemporaryFile(dir=path.parent, prefix=".env.", delete=False) as staged:
            temp = Path(staged.name)
            try:
                staged.write(data)
                staged.flush()
                os.fsync(staged.fileno())
                if before is None:
                    os.link(temp, path)
                else:
                    info = path.stat()
                    os.chown(temp, info.st_uid, info.st_gid)
                    shutil.copystat(path, temp)
                    if dotenv_snapshot(path) != before:
                        raise ValueError("Project configuration changed during setup. Run setup again.")
                    temp.replace(path)
            finally:
                temp.unlink(missing_ok=True)


def configure(directory: Path, origin, mode):
    path = directory / ".env"
    before = dotenv_snapshot(path)
    raw = before.data if os.name == "nt" and before else before
    content = (raw or b"").decode("utf-8")
    lines = content.splitlines(keepends=True)
    entries = list(dotenv_entries(lines))
    saved = {}
    apply_project_defaults(saved, {name: value for _, name, value in entries})
    process = os.environ
    if MODE in process and process[MODE].strip() != mode:
        raise ValueError(f"Unset {MODE} in the process before changing the project mode.")
    for _, name, value in entries:
        key = environment_key(name)
        if key in (ORIGIN, PASSCODE, "VIDEO_MCP_AUTH_TOKEN") and value.strip() != saved[key].strip():
            raise ValueError(f"Conflicting project entries for {key}. Keep the intended value before setup.")
    settings = Settings.from_values({**saved, **process}, [path])
    stored = saved.get(ORIGIN, "").strip()
    if ORIGIN in process and (not settings.public_base_url or
            any(v and https_origin(v) != https_origin(settings.public_base_url) for v in (origin, stored))):
        raise ValueError(f"Unset {ORIGIN} in the process to use the project address.")
    address = https_origin(origin or settings.public_base_url)
    if stored and address != https_origin(stored):
        raise ValueError(f"The project already has another {ORIGIN}. Use a dedicated directory.")
    if settings.http_auth_token or saved.get("VIDEO_MCP_AUTH_TOKEN", "").strip():
        raise ValueError("This project uses a static token. Select a dedicated OAuth-only project.")
    for name, binary in [("FFmpeg", settings.ffmpeg_bin), ("ffprobe", settings.ffprobe_bin),
                         ("yt-dlp", settings.ytdlp_bin)]:
        if not shutil.which(binary):
            raise ValueError(f"Install or configure {name} before enabling Chat delivery.")
    updates = {MODE: mode}
    if not stored and origin:
        updates[ORIGIN] = address
    if not settings.oauth_passcode:
        if PASSCODE in process:
            raise ValueError(f"Unset the empty {PASSCODE} process override before setup.")
        password = getpass("Choose a private OAuth passcode for this instance: ").strip()
        if not password or "\n" in password or "\r" in password:
            raise ValueError("A nonempty one-line passcode is required.")
        updates[PASSCODE] = '"' + password + '"'
    declared = set()
    for index, name, previous in entries:
        key = environment_key(name)
        if key not in updates:
            continue
        declared.add(key)
        if previous == updates[key]:
            continue
        prefix, _, old = lines[index].partition("=")
        ending = old[len(old.rstrip("\r\n")):]
        spacing = old[:len(old) - len(old.lstrip(" \t"))]
        lines[index] = prefix + "=" + spacing + updates[key] + ending
    content = "".join(lines)
    newline = "\r\n" if "\r\n" in content else "\n"
    for key, value in updates.items():
        if key not in declared:
            if content and not content.endswith(("\r", "\n")):
                content += newline
            content += key + "=" + value + newline
    if content.encode() != raw:
        _commit(path, before, content.encode())


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("origin", nargs="?", help="Confirmed HTTPS origin, if not yet configured.")
    parser.add_argument("--mode", choices=("default", "explicit"), default="default")
    args = parser.parse_args()
    use_project_settings()
    try:
        configure(Path.cwd(), args.origin, args.mode)
    except ValueError as exc:
        parser.error(str(exc))
    except OSError:
        parser.error("Cannot commit .env. Check the project permissions and retry.")
    print("Project configured. Start the OAuth-only HTTP service. Public forwarding is still a separate action.")


if __name__ == "__main__":
    main()

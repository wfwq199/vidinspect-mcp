"""Build release ZIPs or upgrade/restore the Manager files in this directory."""

from __future__ import annotations

import argparse
from datetime import datetime
import hashlib
from pathlib import Path, PurePosixPath
import sys
import tempfile
import zipfile

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
from video_manager import __version__

PUBLIC_FILES = {
    "manager.py", "backend_worker.py", "manager.example.json", "start-manager.cmd",
    "README.md", "CHANGELOG.md", "SECURITY.md", "LICENSE",
}
LEGACY_DOCS = {"AUDIT_REPORT.md", "TEST_REPORT.md", "DEPLOYMENT_PLAN.md", "V2_2_2_TEST_REPORT.md", "V2_2_2_DIAGNOSTICS_REPORT.md", "V2_2_2_UPGRADE.md"}
FILE_LIMIT = 4 * 1024 * 1024


def sha256(path: Path) -> str:
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def managed_name(name: str) -> bool:
    path = PurePosixPath(name)
    if (path.is_absolute() or path.as_posix() != name
            or any(part in ("", ".", "..") or ":" in part or "\\" in part for part in path.parts)):
        return False
    if name in PUBLIC_FILES:
        return True
    parts = path.parts
    return (
        len(parts) == 3 and parts[:2] == ("src", "video_manager") and path.suffix == ".py"
        or len(parts) == 2 and parts[0] == "scripts" and path.suffix in (".py", ".ps1")
        or len(parts) == 2 and parts[0] == "tests" and path.suffix == ".py"
    )


def managed_files(root: Path) -> dict[str, bytes]:
    files = [root / name for name in PUBLIC_FILES]
    files.extend((root / "src" / "video_manager").glob("*.py"))
    files.extend((root / "scripts").glob("*"))
    files.extend((root / "tests").glob("*.py"))
    return {
        name: path.read_bytes() for path in sorted(files) if path.is_file() and not path.is_symlink()
        if managed_name(name := path.relative_to(root).as_posix())
    }


def write_zip(path: Path, files: dict[str, bytes]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=7) as archive:
        for name, data in files.items():
            info = zipfile.ZipInfo(name, (2026, 12, 8, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            archive.writestr(info, data)


def verify_zip(path: Path, checksum: str, *, rollback=False) -> dict[str, bytes]:
    if sha256(path).casefold() != checksum.casefold():
        raise ValueError("SHA256 differs from the expected checksum.")
    with zipfile.ZipFile(path) as archive:
        names = set()
        targets = set()
        entries = archive.infolist()
        for entry in entries:
            if rollback and entry.filename in LEGACY_DOCS:
                # Older snapshots included local notes. Leave those files outside program replacement.
                continue
            target = entry.filename.casefold()
            if not managed_name(entry.filename) or target in targets or entry.file_size > FILE_LIMIT:
                raise ValueError(f"Unexpected ZIP entry: {entry.filename}")
            names.add(entry.filename)
            targets.add(target)
        if len(names) > 100 or not {"manager.py", "backend_worker.py", "src/video_manager/__init__.py"} <= names:
            raise ValueError("Incomplete Manager bundle.")
        return {entry.filename: archive.read(entry) for entry in entries if entry.filename in names}


def replace_managed(root: Path, new_files: dict[str, bytes], current: dict[str, bytes]) -> None:
    for name, data in new_files.items():
        target = root / name
        if not target.resolve().is_relative_to(root) or target.is_symlink():
            raise ValueError(f"Unexpected target: {name}")
        target.parent.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=target.parent, delete=False) as stream:
            staging = Path(stream.name)
            try:
                stream.write(data)
                stream.close()
                staging.replace(target)
            finally:
                staging.unlink(missing_ok=True)
    for name in current.keys() - new_files.keys():
        target = root / name
        if target.resolve().is_relative_to(root) and not target.is_symlink():
            target.unlink(missing_ok=True)


def snapshot(root: Path, files: dict[str, bytes]) -> tuple[Path, str]:
    timestamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    path = root / "data" / "release-backups" / f"manager-{timestamp}.zip"
    write_zip(path, files)
    checksum = sha256(path)
    path.with_suffix(".sha256").write_text(f"{checksum}  {path.name}\n", encoding="ascii")
    return path, checksum


def build():
    files = managed_files(ROOT)
    setup = {name: data for name, data in files.items() if not name.startswith("tests/")}
    targets = {
        f"VidInspect-MCP-Manager-V{__version__}-Setup.zip": setup,
        f"VidInspect-MCP-Manager-V{__version__}-Source.zip": files,
    }
    out = ROOT / "dist"
    checksums = []
    for name, items in targets.items():
        path = out / name
        write_zip(path, items)
        checksum = sha256(path)
        if verify_zip(path, checksum) != items:
            raise ValueError(f"Release verification failed for {name}")
        checksums.append(f"{checksum}  {name}")
    (out / "SHA256SUMS.txt").write_text("\n".join(checksums) + "\n", encoding="ascii")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("operation", choices=("package", "backup", "upgrade", "rollback"))
    parser.add_argument("--archive", type=Path)
    parser.add_argument("--sha256")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    if args.operation == "package":
        build()
        return
    current = managed_files(ROOT)
    if args.operation == "backup":
        print(*snapshot(ROOT, current), sep="\n")
        return
    if not args.archive or not args.sha256:
        parser.error("upgrade and rollback require --archive and --sha256")
    proposed = verify_zip(args.archive, args.sha256, rollback=args.operation == "rollback")
    changed = sorted(name for name in current.keys() | proposed.keys() if current.get(name) != proposed.get(name))
    print("\n".join(changed) or "Manager files are already identical.")
    if args.apply and changed:
        backup, checksum = snapshot(ROOT, current)
        try:
            replace_managed(ROOT, proposed, current)
            if managed_files(ROOT) != proposed:
                raise OSError("Manager file verification failed.")
        except Exception:
            replace_managed(ROOT, current, proposed)
            raise
        print(f"Backup: {backup}\nSHA256: {checksum}")


if __name__ == "__main__":
    main()

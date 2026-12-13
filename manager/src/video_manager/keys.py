"""Normalize Gemini keys and replace dotenv entries."""

from __future__ import annotations

import os
import re
import tempfile
from pathlib import Path

from .operations import OperationError


def atomic_bytes(path: Path, data: bytes, *, permissions_from: Path | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    stream = tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False)
    stage = Path(stream.name)
    try:
        with stream:
            if permissions_from is not None:
                import win32security as security
                # Restrict the empty staging file before it contains credentials.
                info = security.DACL_SECURITY_INFORMATION
                acl = security.GetFileSecurity(str(permissions_from), info).GetSecurityDescriptorDacl()
                security.SetNamedSecurityInfo(str(stage), security.SE_FILE_OBJECT,
                                              info | security.PROTECTED_DACL_SECURITY_INFORMATION,
                                              None, None, acl, None)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        stage.replace(path)
    finally:
        stage.unlink(missing_ok=True)


def parse_replacement(raw: bytes, key: str, *, variable: str) -> bytes:
    bom = raw.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if bom else "utf-8"
    text = raw.decode(encoding)
    lines = text.splitlines(keepends=True)
    field = f"{variable}={key}"
    pattern = re.compile(rf"^[ \t]*(?:export[ \t]+)?{re.escape(variable)}[ \t]*=")
    found = False
    for index, line in enumerate(lines):
        if pattern.match(line):
            ending = line[len(line.rstrip("\r\n")):]
            lines[index] = field + ending
            found = True
    if found:
        return "".join(lines).encode(encoding)
    ending = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith(("\r", "\n")):
        text += ending
    return (text + field + ending).encode(encoding)


def normalize_api_key(raw: str) -> str:
    if not isinstance(raw, str) or raw.splitlines() != [raw] or "\x00" in raw:
        raise OperationError("API Key 格式无效。")
    key = raw.strip()
    if not key or not key.isascii() or not key.isprintable() or any(char.isspace() for char in key):
        raise OperationError("API Key 格式无效。")
    return key

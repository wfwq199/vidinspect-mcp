"""Normalize Gemini keys and replace dotenv entries."""

from __future__ import annotations

from .operations import OperationError


def parse_replacement(raw: bytes, key: str, *, variable: str) -> bytes:
    from video_mcp.config import dotenv_entries, environment_key, profile_keys_from_values

    bom = raw.startswith(b"\xef\xbb\xbf")
    encoding = "utf-8-sig" if bom else "utf-8"
    text = raw.decode(encoding)
    lines = text.splitlines(keepends=True)
    entries = list(dotenv_entries(lines))
    current = profile_keys_from_values([{name: value for _, name, value in entries}])
    if any(value == key for name, value in current.items() if name != variable):
        raise OperationError("Free 和 Paid 需要两个独立项目的密钥。")
    found = False
    for index, name, previous in entries:
        if environment_key(name) == variable:
            found = True
            if previous.strip() != key:
                line = lines[index]
                ending = line[len(line.rstrip("\r\n")):]
                lines[index] = f"{name}={key}{ending}"
    if found:
        return "".join(lines).encode(encoding)
    ending = "\r\n" if "\r\n" in text else "\n"
    if text and not text.endswith(("\r", "\n")):
        text += ending
    return (text + f"{variable}={key}" + ending).encode(encoding)


def normalize_api_key(raw: str) -> str:
    if not isinstance(raw, str) or raw.splitlines() != [raw] or "\x00" in raw:
        raise OperationError("API Key 格式无效。")
    key = raw.strip()
    if not key or not key.isascii() or not key.isprintable() or any(char.isspace() for char in key):
        raise OperationError("API Key 格式无效。")
    return key

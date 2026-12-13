"""Environment diagnostics and OS-specific installation guidance."""

from __future__ import annotations

import importlib.util
import os
import platform
import shutil
import sys
from dataclasses import asdict, dataclass
from typing import Any

from .config import PROFILE_KEYS


@dataclass
class DependencyStatus:
    name: str
    kind: str  # "binary" | "python" | "env"
    available: bool
    detail: str
    required_for: str
    install_hint: str = ""


def _package_available(module_name: str) -> bool:
    top = module_name.split(".")[0]
    if importlib.util.find_spec(top) is None:
        return False
    try:
        return importlib.util.find_spec(module_name) is not None
    except ModuleNotFoundError:
        return False


def _detect_mcp_sdk_mode(pkg_fn) -> str:
    if pkg_fn("mcp.server.mcpserver"):
        return "v2 (MCPServer)"
    if pkg_fn("mcp"):
        return "installed (SDK 2.x required)"
    return "not installed"


def _install_hints_for_os(system_name: str) -> dict[str, str]:
    sys_lower = system_name.lower()
    if "windows" in sys_lower:
        return {
            "ffmpeg": "winget install --id Gyan.FFmpeg --exact",
            "ffprobe": "Included with Gyan.FFmpeg: winget install --id Gyan.FFmpeg --exact",
            "yt-dlp": "winget install --id yt-dlp.yt-dlp --exact  (or pip install -U yt-dlp)",
            "deno": "winget install --id DenoLand.Deno --exact",
        }
    if "darwin" in sys_lower or "mac" in sys_lower:
        return {
            "ffmpeg": "brew install ffmpeg",
            "ffprobe": "Included with Homebrew ffmpeg: brew install ffmpeg",
            "yt-dlp": "brew install yt-dlp",
            "deno": "brew install deno",
        }
    return {
        "ffmpeg": "sudo apt install ffmpeg",
        "ffprobe": "Included with ffmpeg: sudo apt install ffmpeg",
        "yt-dlp": 'pipx install "yt-dlp[default,curl-cffi]"  (or pip install -U yt-dlp)',
        "deno": "curl -fsSL https://deno.land/install.sh | sh",
    }


def collect_environment_report(
    *,
    system_name: str | None = None,
    which_fn=shutil.which,
    pkg_fn=_package_available,
    env: dict[str, str] | None = None,
    configured_profiles=None,
) -> dict[str, Any]:
    """Inspect binaries, Python packages, and API keys."""
    os_name = system_name or platform.system()
    hints = _install_hints_for_os(os_name)
    env_map = env if env is not None else dict(os.environ)

    items: list[DependencyStatus] = []

    py_ok = sys.version_info >= (3, 11)
    items.append(
        DependencyStatus(
            name="python",
            kind="binary",
            available=py_ok,
            detail=f"{sys.version_info.major}.{sys.version_info.minor}.{sys.version_info.micro}",
            required_for="Core runtime (>=3.11)",
            install_hint="Install Python 3.11+",
        )
    )

    binary_specs = [
        ("ffmpeg", "Frame extraction, 3x3 grid sheets, audio extraction"),
        ("ffprobe", "Video metadata probing (duration, fps, resolution, audio codec)"),
        ("yt-dlp", "Online video URLs (Bilibili / YouTube) metadata, subtitles, download"),
        ("deno", "YouTube JS signature solving for latest yt-dlp (optional for local files)"),
    ]
    for bin_name, purpose in binary_specs:
        found = which_fn(bin_name)
        items.append(
            DependencyStatus(
                name=bin_name,
                kind="binary",
                available=bool(found),
                detail=found or "not found in PATH",
                required_for=purpose,
                install_hint=hints[bin_name],
            )
        )

    mcp_mode = _detect_mcp_sdk_mode(pkg_fn)
    mcp_ok = mcp_mode == "v2 (MCPServer)"
    items.append(
        DependencyStatus(
            name="mcp",
            kind="python",
            available=mcp_ok,
            detail=mcp_mode,
            required_for="MCP SDK 2.x (STDIO and Streamable HTTP)",
            install_hint='pip install "mcp>=2.3.0,<3"',
        )
    )

    pkg_specs = [
        ("google.genai", "Gemini native audio+visual video proxy engine", "pip install google-genai"),
        ("PIL", "High-quality Pillow 3x3 timestamped grid sheets", "pip install Pillow"),
    ]
    for pkg_name, purpose, hint in pkg_specs:
        ok = pkg_fn(pkg_name)
        items.append(
            DependencyStatus(
                name=pkg_name,
                kind="python",
                available=ok,
                detail="installed" if ok else "not installed",
                required_for=purpose,
                install_hint=hint,
            )
        )

    if configured_profiles is None:
        configured_profiles = {profile for profile, variable in PROFILE_KEYS.items()
                               if env_map.get(variable, "").strip()}
    for profile, variable in PROFILE_KEYS.items():
        configured = profile in configured_profiles
        items.append(
            DependencyStatus(
                name=variable,
                kind="env",
                available=configured,
                detail="configured" if configured else "unset",
                required_for=f"Gemini {profile.title()} Profile",
                install_hint=f"Set {variable} in the server working directory .env",
            )
        )

    by_name = {item.name: item.available for item in items}
    engines_ready = {
        "gemini_native": bool(configured_profiles) and by_name["google.genai"],
        "local_media": by_name["ffmpeg"] and by_name["ffprobe"],
        "online_urls": by_name["yt-dlp"],
        "mcp_sdk": mcp_ok,
        "streamable_http": mcp_ok,
        "stdio": mcp_ok,
    }

    missing_recommended = [
        asdict(item)
        for item in items
        if not item.available and item.name in {"ffmpeg", "ffprobe", "mcp", "PIL", "google.genai"}
    ]

    return {
        "os": os_name,
        "python_version": sys.version.split()[0],
        "mcp_sdk_mode": mcp_mode,
        "engines_ready": engines_ready,
        "dependencies": [asdict(item) for item in items],
        "missing_recommended": missing_recommended,
    }

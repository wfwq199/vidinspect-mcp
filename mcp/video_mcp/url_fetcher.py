"""Online video URL funnel (yt-dlp): Tier-1 metadata/subtitles first, Tier-2 low-bitrate download.

All real yt-dlp executions are routed through `OutboundSSRFProxy` (`--proxy http://127.0.0.1:<port>`)
so initial requests, HTTP/HTTPS redirects, and extracted media/subtitle URLs enforce the SSRF boundary
during the actual download phase without relying on unsupported yt-dlp CLI flags.
"""

from __future__ import annotations

import json
import os
import stat
import re
import subprocess
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from .cache import build_cache_key, operation_lock
from .media_storage import (
    MediaCacheAccessDenied, publish_file, readable_media, secure_staged_file, staging_directory,
)
from .tool_diagnostics import log_media_failure, stage
from .media import CommandRunner, default_command_runner
from .models import VideoMetadata
from .security import OutboundSSRFProxy, validate_outbound_url
from .subtitles import SubtitleCue, load_subtitle_file


def detect_platform(url: str) -> str:
    host = urlsplit(url.strip()).netloc.lower()
    if "youtube.com" in host or "youtu.be" in host:
        return "youtube"
    if "bilibili.com" in host or "b23.tv" in host:
        return "bilibili"
    return host or "web"


@dataclass
class UrlFetchResult:
    metadata: VideoMetadata
    subtitle_cues: list[SubtitleCue] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)


def _base_ytdlp_cmd(
    ytdlp_bin: str,
    cookies_from_browser: str = "",
    *,
    proxy_url: str,
) -> list[str]:
    cmd = [ytdlp_bin, "--ignore-config", "--no-playlist", "--no-warnings", "--proxy", proxy_url]
    if cookies_from_browser:
        cmd.extend(["--cookies-from-browser", cookies_from_browser])
    return cmd


class MediaAccessContextRequired(RuntimeError):
    """The extractor explicitly reported that it requires fresh access cookies."""


class MediaHTTPForbidden(RuntimeError):
    """The extractor reported an upstream HTTP 403 response."""


def _raise_if_ytdlp_failed(
    proc: subprocess.CompletedProcess[str],
    action: str,
    *,
    blocked_targets: list[str] | None = None,
) -> None:
    if blocked_targets:
        raise PermissionError(f"yt-dlp {action} blocked by SSRF egress guard.")
    if proc.returncode == 0:
        return
    stderr = (proc.stderr or "").strip()
    if "Blocked by SSRF" in stderr:
        raise PermissionError(f"yt-dlp {action} blocked by SSRF egress guard.")
    if re.search(r"fresh cookies(?: \(not necessarily logged in\))? are needed", stderr, re.I):
        raise MediaAccessContextRequired("The platform extractor reported that fresh cookies are required.")
    if re.search(r"(?:HTTP(?: Error)?\s+403\b|403 Forbidden)", stderr, re.I):
        raise MediaHTTPForbidden(f"yt-dlp {action} received HTTP 403 Forbidden.")
    raise RuntimeError(f"yt-dlp {action} failed (exit {proc.returncode}).")


def _run_ytdlp_with_ssrf_guard(
    build_cmd_fn: Any,
    *,
    runner: CommandRunner,
) -> tuple[subprocess.CompletedProcess[str], list[str]]:
    with OutboundSSRFProxy() as proxy:
        proc = runner(build_cmd_fn(proxy.proxy_url))
        return proc, list(proxy.blocked_targets)


@stage("metadata_fetch")
def fetch_url_metadata_and_subtitles(
    url: str,
    work_dir: Path | None,
    *,
    ytdlp_bin: str = "yt-dlp",
    cookies_from_browser: str = "",
    runner: CommandRunner = default_command_runner,
) -> UrlFetchResult:
    """Tier-1 funnel: fetch metadata and native/auto captions WITHOUT downloading video bytes."""
    clean_url = validate_outbound_url(url)
    if work_dir is not None:
        work_dir.mkdir(parents=True, exist_ok=True)

    def _build_cmd(proxy_url: str) -> list[str]:
        cmd = _base_ytdlp_cmd(ytdlp_bin, cookies_from_browser, proxy_url=proxy_url) + [
            "--skip-download", "--dump-single-json",
        ]
        if work_dir is not None:
            cmd.extend(["--write-sub", "--write-auto-sub", "--sub-format", "vtt/srt/best",
                        "--sub-langs", "zh-Hans,zh-CN,zh,en.*,en", "-o", str(work_dir / "subs")])
        return [*cmd, clean_url]

    proc = None
    try:
        proc, blocked = _run_ytdlp_with_ssrf_guard(_build_cmd, runner=runner)
        _raise_if_ytdlp_failed(proc, "metadata/subtitle fetch", blocked_targets=blocked)
        info: dict[str, Any] = json.loads(proc.stdout or "{}")
    except Exception as exc:
        log_media_failure(exc, url, proc, "metadata_fetch")
        raise
    platform = detect_platform(clean_url)
    meta = VideoMetadata(
        source=clean_url,
        source_type="url",
        title=str(info.get("title") or clean_url),
        duration_sec=float(info.get("duration") or 0.0),
        width=int(info.get("width") or 0),
        height=int(info.get("height") or 0),
        fps=float(info.get("fps") or 0.0),
        has_audio=True,
        audio_codec=str(info.get("acodec") or ""),
        video_codec=str(info.get("vcodec") or ""),
        file_size_bytes=int(info.get("filesize") or 0),
        platform=platform,
    )
    if work_dir is None:
        return UrlFetchResult(metadata=meta)

    cues: list[SubtitleCue] = []
    warnings: list[str] = []
    sub_files = sorted(
        p for p in work_dir.glob("subs*") if p.suffix.lower() in {".vtt", ".srt", ".json"} and p.is_file()
    )
    if sub_files:
        try:
            cues = load_subtitle_file(sub_files[0])
        except Exception as exc:  # pragma: no cover - defensive
            warnings.append(f"Failed to parse downloaded subtitle file {sub_files[0].name}: {exc}")
    else:
        warnings.append("No native/auto platform subtitles found in Tier-1 check.")

    return UrlFetchResult(metadata=meta, subtitle_cues=cues, warnings=warnings)


def completed_media(directory: Path) -> Path | None:
    for suffix in (".mp4", ".webm", ".mkv", ".mov", ".m4v", ".avi", ".flv", ".ts", ".3gp", ".ogv"):
        path = directory / ("video_low" + suffix)
        try:
            info = path.lstat()
            if not stat.S_ISREG(info.st_mode) or (
                os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
            ):
                raise MediaCacheAccessDenied("unsafe_file")
            if readable_media(path):
                return path
        except FileNotFoundError:
            continue
        except MediaCacheAccessDenied:
            raise
        except PermissionError as exc:
            raise MediaCacheAccessDenied("read", exc) from None
    return None


def shared_media_dir(root: Path, url: str) -> Path:
    return root / build_cache_key(url, engine="media-routing", detail="preview") / "work"


@stage("media_download")
def download_video(
    url: str,
    work_dir: Path,
    *,
    ytdlp_bin: str = "yt-dlp",
    cookies_from_browser: str = "",
    runner: CommandRunner = default_command_runner,
) -> Path:
    """Download through the guarded media cache using the downloader’s format selection."""
    proc = None
    try:
        if cached := completed_media(work_dir):
            validate_outbound_url(url, resolve_dns=False)
            return cached
        clean_url = validate_outbound_url(url)
        work_dir.mkdir(parents=True, exist_ok=True)
        target_path = work_dir / "video_low.mp4"

        def _build_cmd(proxy_url: str) -> list[str]:
            return _base_ytdlp_cmd(ytdlp_bin, cookies_from_browser, proxy_url=proxy_url) + [
                "--merge-output-format",
                "mp4",
                "-o",
                str(staged),
                clean_url,
            ]

        with operation_lock(work_dir):
            if cached := completed_media(work_dir):
                return cached
            with staging_directory(work_dir) as tmp:
                staged = Path(tmp) / target_path.name
                proc, blocked = _run_ytdlp_with_ssrf_guard(_build_cmd, runner=runner)
                _raise_if_ytdlp_failed(proc, "video download", blocked_targets=blocked)
                completed = completed_media(Path(tmp))
                if completed is None:
                    raise FileNotFoundError("The downloader produced no completed video.")
                secure_staged_file(completed)
                return publish_file(completed, work_dir / completed.name)
    except MediaCacheAccessDenied:
        raise
    except Exception as exc:
        log_media_failure(exc, url, proc)
        raise

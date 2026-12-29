"""Online video URL funnel (yt-dlp): Tier-1 metadata/subtitles first, Tier-2 low-bitrate download.

All real yt-dlp executions are routed through `OutboundSSRFProxy` (`--proxy http://127.0.0.1:<port>`)
so initial requests, HTTP/HTTPS redirects, and extracted media/subtitle URLs enforce the SSRF boundary
during the actual download phase without relying on unsupported yt-dlp CLI flags.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import stat
import re
import subprocess
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Literal
from urllib.parse import urlsplit

from .cache import build_cache_key, is_url, media_identity, media_stamp, normalize_url, operation_lock
from .config import Settings
from .gemini_profiles import atomic_json
from .media_storage import (
    MediaCacheAccessDenied, publish_file, read_media_bytes, readable_media, secure_staged_file, staging_directory,
)
from .tool_diagnostics import DeliveryError, OperationInProgress, log_media_failure, stage
from .media import CommandRunner, default_command_runner, probe_container
from .models import VideoMetadata
from .security import OutboundSSRFProxy, validate_outbound_url, validate_outbound_redirects
from .subtitles import SubtitleCue, load_subtitle_file


@dataclass(frozen=True)
class VideoSource:
    url: str
    bv: str = ""
    public_id: str = ""


def parse_source(source: str, *, remote_only: bool = False) -> VideoSource:
    """Expand only an entire BV. Keep the report URL separate from the public media key."""
    url = source.strip()
    if re.fullmatch(r"BV[0-9A-Za-z]{10}", url):
        url = "https://www.bilibili.com/video/" + url
    if not is_url(url):
        if remote_only:
            raise ValueError("This endpoint accepts video URLs and BV identifiers only.")
        return VideoSource(source)
    parts = urlsplit(url)
    match = re.fullmatch(r"/video/(BV[0-9A-Za-z]{10})/?", parts.path)
    if not match or parts.hostname not in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
        return VideoSource(url)
    bv = match[1]
    # An ambiguous BV is still a BV request. Never fall through to a paid report.
    port = "443" if parts.scheme == "https" else "80"
    if (parts.netloc.lower() not in {parts.hostname, f"{parts.hostname}:{port}"}
            or any(c.isspace() or ord(c) < 32 for c in url)):
        return VideoSource(url, bv)
    public = urlsplit(normalize_url(url))
    if ("=" in public.fragment or "@" in public.fragment
            or public.query and not re.fullmatch(r"p=[1-9][0-9]*", public.query)):
        return VideoSource(url, bv)
    return VideoSource(url, bv, public._replace(path=parts.path.removesuffix("/")).geturl())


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
    private=False,
) -> UrlFetchResult:
    """Tier-1 funnel: fetch metadata and native/auto captions WITHOUT downloading video bytes."""
    clean_url = validate_outbound_url(url)
    if work_dir is not None:
        work_dir.mkdir(parents=True, exist_ok=True)

    def _build_cmd(proxy_url: str) -> list[str]:
        cmd = _base_ytdlp_cmd(ytdlp_bin, cookies_from_browser, proxy_url=proxy_url) + [
            "--skip-download", "--dump-single-json",
        ]
        if subtitle_dir is not None:
            cmd.extend(["--no-simulate", "--write-sub", "--write-auto-sub", "--sub-format", "vtt/srt/best",
                        "--sub-langs", "zh-Hans,zh-CN,zh,en.*,en", "-o", str(Path(subtitle_dir) / "subs")])
        return [*cmd, clean_url]

    # Report directories survive refreshes. Only this invocation can populate the subtitle directory.
    subtitles = staging_directory(work_dir, prefix=".subs-") if work_dir is not None else nullcontext()
    with subtitles as subtitle_dir:
        proc = None
        try:
            proc, blocked = _run_ytdlp_with_ssrf_guard(_build_cmd, runner=runner)
            _raise_if_ytdlp_failed(proc, "metadata/subtitle fetch", blocked_targets=blocked)
            info: dict[str, Any] = json.loads(proc.stdout or "{}")
            if "id" in info and (source := parse_source(clean_url)).public_id:
                _check_public_id(source, info["id"])
        except Exception as exc:
            if not private and not cookies_from_browser:
                log_media_failure(exc, url, proc, "metadata_fetch")
            raise
        cues, warnings = _downloaded_subtitles(Path(subtitle_dir)) if subtitle_dir else ([], [])

    platform = detect_platform(clean_url)
    codec = str(info.get("acodec") or "")
    if codec in ("", "none"):
        # The selected video format may omit a separately advertised audio stream.
        codec = _format_audio_codec(info.get("formats"))
    meta = VideoMetadata(
        source=clean_url,
        source_type="url",
        title=str(info.get("title") or clean_url),
        duration_sec=float(info.get("duration") or 0.0),
        width=int(info.get("width") or 0),
        height=int(info.get("height") or 0),
        fps=float(info.get("fps") or 0.0),
        has_audio=codec != "none",
        audio_codec=codec,
        video_codec=str(info.get("vcodec") or ""),
        file_size_bytes=int(info.get("filesize") or 0),
        platform=platform,
    )
    return UrlFetchResult(metadata=meta, subtitle_cues=cues, warnings=warnings)


def _downloaded_subtitles(directory: Path) -> tuple[list[SubtitleCue], list[str]]:
    files = sorted(p for p in directory.glob("subs.*") if p.suffix.lower() in {".vtt", ".srt", ".json"} and p.is_file())
    if not files:
        return [], ["No native/auto platform subtitles found in Tier-1 check."]
    try:
        return load_subtitle_file(files[0]), []
    except (OSError, ValueError, TypeError, OverflowError) as exc:
        return [], [f"Failed to parse downloaded subtitle file ({type(exc).__name__})."]


def _plain_entry(info, kind):
    return kind(info.st_mode) and not (
        os.name == "nt" and info.st_file_attributes & stat.FILE_ATTRIBUTE_REPARSE_POINT
    )


def _slot_exists(directory):
    try:
        info = directory.lstat()
    except FileNotFoundError:
        return False
    except PermissionError as exc:
        raise MediaCacheAccessDenied("read", exc) from None
    if not _plain_entry(info, stat.S_ISDIR):
        raise MediaCacheAccessDenied("unsafe_file")
    return True


def completed_media(directory: Path) -> Path | None:
    for suffix in (".mp4", ".webm", ".mkv", ".mov", ".m4v", ".avi", ".flv", ".ts", ".3gp", ".ogv"):
        path = directory / ("video_low" + suffix)
        try:
            info = path.lstat()
            if not _plain_entry(info, stat.S_ISREG):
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


def shared_media_dir(root: Path, url: str, scope: str = "") -> Path:
    return root / build_cache_key(url, engine="media-routing", detail="preview", session_id=scope) / "work"


def access_scope(settings):
    # A browser selector distinguishes configured contexts, not accounts inside one browser.
    selector = settings.ytdlp_cookies_from_browser
    return "browser:" + hashlib.sha256(selector.encode()).hexdigest() if selector else ""


PUBLIC_WAIT_SECONDS = 30
_PUBLIC_ANALYSIS = ("verified", "analysis")
_PUBLIC_SLOTS = (*_PUBLIC_ANALYSIS, "frames")
_PRIVATE_SLOTS = ("with-audio", "silent")
_SLOT_NAME = re.compile(r"([a-z-]+)(?:\.([1-9][0-9]*))?")
# Both are evidence against source silence. Only an actual track qualifies the file as audible.
_AUDIO_EVIDENCE = ("audio", "missing")
_AV_FORMAT = "bv[vcodec^=avc1]+ba[acodec^=mp4a]/b[ext=mp4][vcodec^=avc1][acodec^=mp4a]"
PUBLIC_FORMAT = _AV_FORMAT + "/bv[vcodec^=avc1]"
# One selection per request. Prefer a reusable copy, then the normal analysis formats.
ANALYSIS_FORMAT = _AV_FORMAT + "/bv*+ba/b/bv"


def public_directory(root, parsed):
    return shared_media_dir(root / "public-bv", parsed.public_id)


def _slots(work, order):
    """Prefer newer copies without redirecting a plan or keeping a separate current-file pointer."""
    choices = []
    try:
        for entry in work.iterdir():
            match = _SLOT_NAME.fullmatch(entry.name)
            if match and match[1] in order:
                choices.append((-int(match[2] or 0), order.index(match[1]), entry.name))
    except FileNotFoundError:
        return
    except PermissionError as exc:
        raise MediaCacheAccessDenied("read", exc) from None
    for _, _, name in sorted(choices):
        directory = work / name
        if _slot_exists(directory):
            yield directory


def _next_slot(work, kind, directory, order):
    # Existing files may be pinned. Only allocate a new revision when the natural
    # location would overwrite a copy or be hidden behind a formerly preferred one.
    if not directory or directory == work:
        return kind
    previous, _, revision = directory.name.partition(".")
    number = int(revision or 0)
    if order.index(kind) >= order.index(previous):
        number += 1
    return f"{kind}.{number}" if number else kind


@dataclass(frozen=True)
class MediaTarget:
    directory: Path
    public: VideoSource | None = None
    scope: str = ""

    @stage("media_delivery")
    def latest(self) -> tuple[Path | None, PublishedVideo | None, dict | None]:
        """Select the newest location before testing availability. Cleanup does not undo a selection."""
        work = self.directory
        slots = _PUBLIC_SLOTS if self.public else _PRIVATE_SLOTS
        directory = next(_slots(work, slots), None if self.public else work)
        if directory is None:
            return None, None, None
        path = completed_media(directory)
        if not path and self.public:
            entries = list(directory.iterdir())
            if not entries:
                return directory, None, None
            if entries != [directory / "video_low.json"]:
                raise DeliveryError("Unexpected files in the incomplete media directory. Check the cache.")
        proof = _proof(directory, public=self.public)
        if not path:
            return (directory if proof or directory != work else None), None, proof
        if not proof or media_stamp(path) != proof["stamp"]:
            if self.public:
                raise DeliveryError("The verified public copy has changed. Check the cached file.")
            # Replacement invalidates the digest, not the evidence against silence.
            return directory, None, dict(proof, content_identity="") if proof else None
        return directory, _from_proof(path, proof), proof

    def cached_path(self, *, frames_only=False):
        _, video, _ = self.latest()
        return video.path if video and video.supports("frames" if frames_only else "analysis") else None

    def report_binding(self, source_codec="", *, identify=True) -> tuple[str | None, bool]:
        """Return the confirmed digest and audio eligibility, never a path to evicted media."""
        with operation_lock(self.directory, timeout_sec=PUBLIC_WAIT_SECONDS):
            directory, video, proof = self.latest()
            if video:
                video = _apply_evidence(self.directory, video, source_codec, public=self.public)
                if identify and self.public:
                    video = _identify_public(video)
                return video.identity, video.complete
            if source_codec not in ("", "none"):
                _require_audio(self.directory)
            if not proof:
                return (None if directory else ""), False
            tracks = proof["tracks"]
            complete = tracks == "audio" or (tracks == "silent" and not (self.directory / ".audio-required").exists())
            return proof["content_identity"] or None, complete


def media_target(settings, url, parsed=None):
    scope = access_scope(settings)
    if settings.public_bv_cache and not scope:
        source = parsed or parse_source(url)
        if source.public_id:
            return MediaTarget(public_directory(settings.cache_dir, source), source)
    return MediaTarget(shared_media_dir(settings.cache_dir, url, scope), scope=scope)


def _bound_location(root, url, plan):
    """A plan keeps its original storage class across listener changes."""
    scope = plan["media_scope"]
    source = None
    if "media_store" in plan:
        store = plan["media_store"]
        match = _SLOT_NAME.fullmatch(store) if isinstance(store, str) else None
        if match and match[1] in _PUBLIC_ANALYSIS and not scope:
            source = parse_source(url)
        elif not match or match[1] not in _PRIVATE_SLOTS:
            raise DeliveryError("Invalid media store in the saved segment plan.")
    else:
        store = ""
    work = public_directory(root, source) if source else shared_media_dir(root, url, scope)
    return MediaTarget(work, source, scope=scope), work / store


class MediaQualificationError(DeliveryError):
    """The bound copy cannot establish its eligibility for new work."""


class MissingAudioTrack(MediaQualificationError):
    def __init__(self):
        super().__init__("Audio is missing and silence was not confirmed. The audiovisual analysis is incomplete.")


def _require_video(meta):
    if (meta.width <= 0 or meta.height <= 0 or not meta.video_codec or meta.duration_sec <= 0
            or not math.isfinite(meta.duration_sec) or not math.isfinite(meta.fps)):
        raise DeliveryError("The source did not provide a complete video.")


def _format_audio_codec(tracks):
    """One audio stream suffices. Silence requires every format to rule it out."""
    if not isinstance(tracks, list) or not tracks:
        return ""
    result = "none"
    for track in tracks:
        codec = track.get("acodec") if isinstance(track, dict) else None
        if not isinstance(codec, str) or not codec:
            result = ""
        elif codec != "none":
            return codec
    return result


Tracks = Literal["audio", "silent", "missing", "unknown"]


def _tracks(has_audio: bool, tier: str, prior: Tracks, inventory: str | None = None) -> Tracks:
    """None means the same cached file. A fresh inventory can also be empty (unknown)."""
    if has_audio:
        return "audio"
    if tier not in ("", "none") or inventory not in (None, "", "none"):
        return "missing"
    if prior in _AUDIO_EVIDENCE and not (tier == inventory == "none"):
        # One source's 'none' does not cancel evidence from the other.
        return "missing"
    if inventory is None:
        return prior
    return "silent" if inventory == "none" else "unknown"


@dataclass(frozen=True)
class PublishedVideo:
    path: Path
    stamp: list
    tracks: Tracks
    cache_hit: bool
    metadata: VideoMetadata
    identity: str = ""
    target: MediaTarget | None = None

    @contextmanager
    def submission(self):
        """Order the local decision against observations. Never hold a lock for an SDK call."""
        target = self.target
        silent = self.tracks == "silent"
        lock = operation_lock(target.directory, timeout_sec=PUBLIC_WAIT_SECONDS) if silent else nullcontext()
        with lock:
            try:
                stamp = media_stamp(self.path)
            except FileNotFoundError:
                raise MediaQualificationError("The selected video was removed before submission.") from None
            if stamp != self.stamp:
                raise MediaQualificationError("The selected video changed before submission.")
            if silent:
                proof = _proof(self.path.parent, public=target.public)
                if not proof or proof["stamp"] != self.stamp:
                    raise MediaQualificationError("The selected video lost its media proof.")
                current = _apply_evidence(target.directory, _from_proof(self.path, proof), "",
                                          public=target.public, bound=True)
                if not current.complete:
                    raise MissingAudioTrack()
            yield

    @property
    def slot(self):
        return self.path.parent.name.partition(".")[0]

    @property
    def has_audio(self):
        return self.tracks == "audio"

    @property
    def complete(self):
        return self.tracks in ("audio", "silent")

    def supports(self, purpose):
        return purpose == "frames" or (self.complete and (purpose == "analysis" or self.slot == "verified"))


def analysis_video(settings, url, runner, target=None, *, source_metadata=None, frames_only=False):
    target = target or media_target(settings, url)
    result = download_video(settings, url, target, runner, purpose="frames" if frames_only else "analysis",
                            source_codec=source_metadata.audio_codec if source_metadata else None)
    return result.path, result.metadata


def _check_public_id(source, video_id):
    # Only ask yt-dlp for the selected ID and the source audio flags, never extractor URLs.
    part = urlsplit(source.public_id).query.removeprefix("p=") or "1"
    valid_ids = {source.bv + "_p" + part}
    if part == "1":
        valid_ids.add(source.bv)
    if not isinstance(video_id, str) or video_id not in valid_ids:
        raise DeliveryError("The downloader returned a different BV or part.")


def _is_compatible(meta, fmt):
    brand = fmt.get("tags", {}).get("major_brand", "").lower()
    return ("mp4" in fmt.get("format_name", "").split(",")
            and brand.startswith(("iso", "mp4", "avc1", "dash", "m4v"))
            and meta.video_codec == "h264"
            and (not meta.has_audio or meta.audio_codec == "aac"))


def public_video(settings, source, runner) -> PublishedVideo:
    target = MediaTarget(public_directory(settings.cache_dir, source), source)
    return download_video(settings, source.url, target, runner, purpose="delivery")


def _media_record(path):
    try:
        info = path.lstat()
        if not _plain_entry(info, stat.S_ISREG):
            raise MediaCacheAccessDenied("unsafe_file")
        record = json.loads(read_media_bytes(path, info.st_size))
    except MediaCacheAccessDenied:
        raise
    except PermissionError as exc:
        raise MediaCacheAccessDenied("read", exc) from None
    except ValueError:
        raise MediaQualificationError("Invalid media proof.") from None
    if not isinstance(record, dict):
        raise MediaQualificationError("Invalid media proof.")
    return record


def _stored_identity(record):
    digest = record.get("content_identity")
    if not isinstance(digest, str) or not re.fullmatch(r"sha256:[0-9a-f]{64}", digest):
        raise MediaQualificationError("Invalid media digest.")
    return digest


def _proof(directory, *, public):
    """Disk boundary for a managed copy. Do not persist source URLs or host paths."""
    try:
        proof = _media_record(directory / ("video_low.json" if public else "source-tracks.json"))
    except FileNotFoundError:
        if not public:
            return None  # No download context is established for an unmarked private file.
        raise MediaQualificationError("Missing public media proof.") from None
    stamp = proof.get("stamp")
    if (not isinstance(stamp, list) or len(stamp) != 5 or not all(type(i) is int for i in stamp)
            or proof.keys() != {"stamp", "tracks", "slot", "probe", "content_identity"}):
        raise MediaQualificationError("Invalid media proof.")
    if not public or proof["content_identity"] != "":
        _stored_identity(proof)
    slot = directory.name if public else "private"
    valid = {"verified": ("audio", "silent", "missing"), "analysis": ("audio", "silent", "missing"),
             "frames": ("unknown", "missing"), "private": ("audio", "silent", "missing", "unknown")}
    if proof["slot"] != slot or proof["tracks"] not in valid[slot.partition(".")[0]]:
        raise MediaQualificationError("Media proof does not match its storage class.")
    data = proof["probe"]
    if (not isinstance(data, dict) or data.keys() != _PROBE_FIELDS
            or not all(type(data[k]) in (int, float) and math.isfinite(data[k]) for k in ("duration_sec", "fps"))
            or not all(type(data[k]) is int and data[k] > 0 for k in ("width", "height"))
            or not all(isinstance(data[k], str) for k in ("audio_codec", "video_codec"))
            or data["duration_sec"] <= 0 or not data["video_codec"]):
        raise MediaQualificationError("Invalid media probe in cache.")
    return proof


_PROBE_FIELDS = {"duration_sec", "width", "height", "fps", "video_codec", "audio_codec"}


def _save_proof(video, *, public):
    if not video.stamp:
        raise DeliveryError("Cannot confirm the published file identity.")
    folder = video.path.parent
    path = folder / ("video_low.json" if public else "source-tracks.json")
    atomic_json(path, {"stamp": video.stamp, "tracks": video.tracks, "content_identity": video.identity,
                       "slot": folder.name if public else "private",
                       "probe": {k: getattr(video.metadata, k) for k in _PROBE_FIELDS}})


def _identify_public(video):
    """Delivery and frame extraction do not need a full content hash."""
    if not video.identity:
        video = replace(video, identity=media_identity(str(video.path)))
        _save_proof(video, public=True)
    return video


def _from_proof(path, proof):
    stamp = proof["stamp"]
    meta = VideoMetadata(source=str(path), source_type="local", title=path.stem,
                         has_audio=proof["tracks"] == "audio", file_size_bytes=stamp[2], **proof["probe"])
    return PublishedVideo(path, stamp, proof["tracks"], True, meta, proof["content_identity"])


def _require_audio(work):
    # Only a negative fact, scoped to this source and identity. No file exists to bind
    # it to during a metadata-only request, cleanup or a failed first download.
    marker = work / ".audio-required"
    if not marker.exists():
        marker.touch(exist_ok=False)


def observe_source_audio(settings, url, metadata):
    """Probes can supply positive evidence, never a standalone proof of silence."""
    if metadata.audio_codec not in ("", "none"):
        media_target(settings, url).report_binding(metadata.audio_codec, identify=False)


def _reclassify(video, tracks, *, public):
    changed = replace(video, tracks=tracks)
    _save_proof(changed, public=public)
    return changed


def _newer_audio(work, directory, *, public):
    """A pinned rendition can predate a conflicting proof for another format of the same source."""
    for newer in _slots(work, _PUBLIC_SLOTS if public else _PRIVATE_SLOTS):
        if newer == directory:
            break
        proof = _proof(newer, public=public)
        if proof and proof["tracks"] in _AUDIO_EVIDENCE:
            return True
    return False


def _apply_evidence(work, video, codec, *, public, bound=False):
    """Re-evaluate just the new source information, never infer a new file identity."""
    prior = "missing" if (work / ".audio-required").exists() else video.tracks
    if bound and prior == "silent" and _newer_audio(work, video.path.parent, public=public):
        prior = "missing"
    current = _tracks(video.has_audio, codec, prior)
    if current != video.tracks:
        return _reclassify(video, current, public=public)
    return video


@stage("media_delivery")
def bound_video(settings, url, plan):
    """Only for new work on an existing plan. A matching digest proves identity, not eligibility."""
    target, directory = _bound_location(settings.cache_dir, url, plan)
    work, public = target.directory, target.public
    if not public and target.scope != access_scope(settings):
        raise MediaQualificationError("The access configuration differs from the saved plan. Use the original context.")
    with operation_lock(work, timeout_sec=PUBLIC_WAIT_SECONDS if public else 0):
        path = completed_media(directory) if _slot_exists(directory) else None
        if not path:
            return None
        stamp = media_stamp(path)
        proof = _proof(directory, public=public)
        if not proof or stamp != proof["stamp"]:
            if stamp != plan["media_stamp"]:
                return None
            raise MediaQualificationError("The selected video lost its media proof.")
        if proof["content_identity"] != plan["content_identity"]:
            return None
        video = _apply_evidence(work, _from_proof(path, proof), "", public=public, bound=True)
        if not video.complete:
            raise MissingAudioTrack()
        return replace(video, target=target)


def _commit_public(completed, work, meta, tracks, slot, identity=""):
    # Renaming a file changes its identity stamp. Move its containing directory only
    # after the final child and its proof are complete, on the same filesystem.
    bundle = completed.parent / slot
    bundle.mkdir()
    path = completed.replace(bundle / completed.name)
    video = PublishedVideo(path, media_stamp(path), tracks, False, meta, identity)
    _save_proof(video, public=True)
    final = publish_file(bundle, work / slot) / path.name
    meta.source = str(final)
    return replace(video, path=final)


def _commit_private(completed, work, meta, tracks, slot=None, identity=""):
    destination = work
    if slot:
        destination = work / slot
        destination.mkdir(exist_ok=True)
        if completed_media(destination):
            raise DeliveryError("A different video is already bound to this storage location.")
    path = publish_file(completed, destination / completed.name)
    meta.source = str(path)
    video = PublishedVideo(path, media_stamp(path), tracks, False, meta, identity or media_identity(str(path)))
    _save_proof(video, public=False)
    return video


def _inventory(formats):
    try:
        return _format_audio_codec(json.loads(formats))
    except ValueError:
        return ""  # Missing or unusable download evidence cannot confirm silence.


@stage("media_delivery")
def _accept_download(completed, stdout, work, settings, runner, public, purpose, source_codec, directory, cached, url):
    video_id, _, formats = stdout.rstrip("\r\n").partition("\t")
    source = public or parse_source(url)
    if source.public_id:
        _check_public_id(source, video_id)
    meta, fmt = probe_container(completed, ffprobe_bin=settings.ffprobe_bin, runner=runner)
    _require_video(meta)
    prior = cached.tracks if cached else "unknown"
    if not cached and (work / ".audio-required").exists():
        prior = "missing"
    inventory = _inventory(formats)
    conflict_error = None
    if (purpose != "frames" and not meta.has_audio and prior in _AUDIO_EVIDENCE
            and inventory == "none" and source_codec is None):
        # Only a fresh, independent declaration can resolve this conflict. Never borrow
        # credentials from the report route for an anonymous delivery.
        try:
            source_codec = fetch_url_metadata_and_subtitles(
                url, None, ytdlp_bin=settings.ytdlp_bin, runner=runner, private=settings.public_bv_cache,
                cookies_from_browser="" if public else settings.ytdlp_cookies_from_browser,
            ).metadata.audio_codec
        except (OSError, ValueError, RuntimeError) as exc:
            conflict_error = exc  # Preserve usable frames before reporting the actual source failure.
    tracks = _tracks(meta.has_audio, source_codec or "", prior, inventory)
    # Delivery can fetch another format without first querying the source. Its audio
    # evidence also invalidates a superseded video-only rendition, even if later evicted.
    if cached and cached.tracks in ("silent", "unknown") and tracks in _AUDIO_EVIDENCE:
        _reclassify(cached, "missing", public=public)
    if tracks in ("missing", "unknown"):
        if not cached:
            if public:
                slot = _next_slot(work, "frames", directory, _PUBLIC_SLOTS)
                cached = _commit_public(completed, work, meta, tracks, slot)
            else:
                slot = _next_slot(work, "silent", directory, _PRIVATE_SLOTS) if directory else None
                cached = _commit_private(completed, work, meta, tracks, slot)
        if conflict_error:
            raise conflict_error
        if purpose != "frames":
            raise MissingAudioTrack()
        return cached

    if public:
        compatible = _is_compatible(meta, fmt)
        if purpose == "delivery" and not compatible:
            raise DeliveryError("Delivery requires H.264 MP4 with AAC audio or confirmed silence.")
        kind = "verified" if compatible else "analysis"
    else:
        kind = "with-audio" if tracks == "audio" else "silent"

    # A new proof can describe the old file only for identical bytes in a suitable location.
    identity = ""
    if (cached and tracks == "silent"
            and (cached.path.parent == work or cached.slot == kind)
            and meta.file_size_bytes == cached.metadata.file_size_bytes):
        identity = media_identity(str(completed))
        if identity == (cached.identity or media_identity(str(cached.path))):
            return _reclassify(replace(cached, identity=identity), tracks, public=public)
    if public:
        if purpose == "analysis" and not identity:
            identity = media_identity(str(completed))
        return _commit_public(completed, work, meta, tracks, _next_slot(work, kind, directory, _PUBLIC_SLOTS), identity)
    slot = _next_slot(work, kind, directory, _PRIVATE_SLOTS) if directory else None
    return _commit_private(completed, work, meta, tracks, slot, identity)


@stage("media_download")
def download_video(
    settings: Settings,
    url: str,
    target: MediaTarget,
    runner: CommandRunner,
    *,
    purpose: Literal["delivery", "analysis", "frames"],
    source_codec: str | None = None,
) -> PublishedVideo:
    """Return a qualified copy for this purpose, including on a hot cache hit."""
    work_dir, public = target.directory, target.public
    analysis = purpose != "delivery"

    def selected(video):
        # Only a report or plan needs a full identity for an anonymous file.
        if public and purpose == "analysis":
            video = _identify_public(video)
        return replace(video, target=target)

    proc = None
    try:
        work_dir.mkdir(parents=True, exist_ok=True)

        def _build_cmd(proxy_url: str) -> list[str]:
            cookies = "" if public else settings.ytdlp_cookies_from_browser
            cmd = _base_ytdlp_cmd(settings.ytdlp_bin, cookies, proxy_url=proxy_url)
            if public:
                cmd.extend(["--no-cache-dir", "-f", ANALYSIS_FORMAT if analysis else PUBLIC_FORMAT])
            cmd.extend(["--no-simulate", "--print", "after_move:%(id)s\t%(formats.:.{format_id,acodec})j"])
            return cmd + [
                "--merge-output-format",
                "mp4",
                "-o",
                str(staged),
                clean_url,
            ]

        with operation_lock(work_dir, timeout_sec=PUBLIC_WAIT_SECONDS if public else 0) as waited:
            directory, cached, proof = target.latest()
            if cached and not public:
                validate_outbound_url(url, resolve_dns=False)
            if cached:
                cached = _apply_evidence(work_dir, cached, source_codec or "", public=public)
                if cached.supports(purpose):
                    return selected(cached)
                if waited and not cached.complete:
                    raise MissingAudioTrack()
            if waited:
                raise OperationInProgress("No completed media was published while waiting.")
            if not cached and (source_codec not in (None, "", "none") or proof and proof["tracks"] in _AUDIO_EVIDENCE):
                _require_audio(work_dir)
            if public and not analysis:
                with stage("redirect_validation"):
                    url = validate_outbound_redirects(url)
                    resolved = public if url == public.url else parse_source(url)
                    if (not resolved.public_id or resolved.bv != public.bv
                            or urlsplit(resolved.public_id).query != urlsplit(public.public_id).query):
                        raise DeliveryError("Redirect did not preserve the public BV and part.")
            clean_url = validate_outbound_url(url)
            with staging_directory(work_dir) as tmp:
                staged = Path(tmp) / "video_low.mp4"
                proc, blocked = _run_ytdlp_with_ssrf_guard(_build_cmd, runner=runner)
                if public and not analysis and not blocked and proc.returncode and "Requested format is not available" in (proc.stderr or ""):
                    raise DeliveryError("No compatible H.264/AAC format is available.")
                _raise_if_ytdlp_failed(proc, "video download", blocked_targets=blocked)
                completed = completed_media(Path(tmp))
                if completed is None:
                    raise FileNotFoundError("The downloader produced no completed video.")
                secure_staged_file(completed)
                result = _accept_download(completed, proc.stdout, work_dir, settings, runner,
                                          public, purpose, source_codec, directory, cached, clean_url)
                if result.complete:
                    (work_dir / ".audio-required").unlink(missing_ok=True)
                return selected(result)
    except MediaCacheAccessDenied:
        raise
    except Exception as exc:
        if not (settings.public_bv_cache or target.scope) and getattr(exc, "video_stage", None) != "metadata_fetch":
            log_media_failure(exc, url, proc)
        raise

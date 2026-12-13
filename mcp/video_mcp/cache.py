"""Content-addressed local cache with file locking and long-context spilling."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import re
from datetime import datetime, timezone
import time
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit, urlunsplit

from .timeline import native_chapters, notice, row_in_window, uncovered_ranges, untimed_chapters
from .models import AudioPeak, TimelineSegment, VideoAnalysisReport, VideoMetadata, format_timestamp


def is_url(source: str) -> bool:
    lower = source.strip().lower()
    return lower.startswith("http://") or lower.startswith("https://")


def normalize_url(url: str) -> str:
    """Keep opaque path and query bytes, including order, repeats and empty values."""
    parts = urlsplit(url.strip())
    host = parts.hostname or ""
    tracking = set()
    if host in {"www.youtube.com", "youtube.com", "m.youtube.com", "youtu.be"}:
        tracking = {"utm_source", "utm_medium", "utm_campaign"}
    elif host in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}:
        tracking = {"spm_id_from", "utm_source", "utm_medium", "utm_campaign"}
    query = "&".join(pair for pair in parts.query.split("&") if pair.partition("=")[0] not in tracking)
    return urlunsplit((parts.scheme, parts.netloc.lower(), parts.path, query, parts.fragment))


def history_url(url: str) -> str:
    """Tolerate the common BV trailing slash only for discovery, never for cache keys."""
    parts = urlsplit(normalize_url(url))
    if (parts.netloc in {"www.bilibili.com", "bilibili.com", "m.bilibili.com"}
            and re.fullmatch(r"/video/BV[0-9A-Za-z]{10}/", parts.path)):
        parts = parts._replace(path=parts.path[:-1])
    return parts.geturl()


def media_stamp(path: Path):
    """Detect changes to a managed copy, including replacement and restored mtime."""
    info = path.stat()
    changed = info.st_ctime_ns
    if os.name == "nt":
        # Windows st_ctime is creation time. FILE_BASIC_INFO also exposes ChangeTime.
        import ctypes
        import msvcrt
        basic = (ctypes.c_longlong * 5)()
        with path.open("rb") as stream:
            handle = ctypes.c_void_p(msvcrt.get_osfhandle(stream.fileno()))
            if not ctypes.windll.kernel32.GetFileInformationByHandleEx(handle, 0, basic, ctypes.sizeof(basic)):
                return None  # Cannot confirm an unchanged copy. Rehash it.
        changed = basic[3]
    return [info.st_dev, info.st_ino, info.st_size, info.st_mtime_ns, changed]


def media_identity(source: str, *, confirmed_sha256: str = "") -> str:
    if is_url(source):
        return f"url:{normalize_url(source)}"
    if confirmed_sha256:
        return f"sha256:{confirmed_sha256}"
    path = Path(source).expanduser().resolve()
    return f"sha256:{compute_file_sha256(path)}" if path.is_file() else f"path:{path}"


def compute_file_sha256(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """Stream-hash a local file without loading large videos into memory."""
    hasher = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(chunk_size)
            if not chunk:
                break
            hasher.update(chunk)
    return hasher.hexdigest()


CACHE_SCHEMA_VERSION = 4


def build_cache_key(
    source: str,
    *,
    engine: str,
    detail: str | None = None,
    focus: str = "",
    media_resolution: str = "",
    model_version: str = "",
    thinking_level: str = "",
    video_fps: float = 0.0,
    clip_window: str = "",
    subtitle_hash: str = "",
    session_id: str = "",
    api_profile: str = "",
    segment_duration_sec: int | None = None,
    confirmed_identity: str = "",
) -> str:
    """Build a stable cache key bound to source content/URL, subtitle, upload session, model version, and config."""
    parts = [
        confirmed_identity or media_identity(source),
        f"schema={CACHE_SCHEMA_VERSION}",
        f"engine={engine}",
        f"profile={api_profile}",
        f"window_width={segment_duration_sec}",
    ]
    if session_id.strip():
        parts.append(f"session={session_id.strip()}")
    if subtitle_hash.strip():
        parts.append(f"sub={subtitle_hash.strip()}")
    if model_version.strip():
        parts.append(f"model={model_version.strip()}")
    norm_think = thinking_level.strip().lower()
    if norm_think and norm_think != "auto":
        parts.append(f"think={norm_think}")
    if detail is not None:
        parts.append(f"detail={detail}")
    if media_resolution.strip():
        parts.append(f"res={media_resolution.strip().lower()}")
    if video_fps > 0:
        rounded_fps = f"{video_fps:.2f}"
        parts.append(f"fps={rounded_fps if float(rounded_fps) == video_fps else video_fps}")
    if clip_window.strip():
        parts.append(f"win={clip_window.strip()}")
    parts.append(f"focus={focus.strip()}")
    raw = json.dumps(parts, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:20]


@contextlib.contextmanager
def file_lock(lock_path: Path, timeout_sec: float = 10.0) -> Iterator[None]:
    """Keep a stable lock file. Ownership belongs to the OS file handle."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    deadline = time.monotonic() + timeout_sec
    with lock_path.open("a+b") as lock:
        lock.seek(0)
        while True:
            try:
                if os.name == "nt":
                    import msvcrt
                    msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
                else:
                    import fcntl
                    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except (PermissionError, BlockingIOError) as exc:
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for cache lock: {lock_path}") from exc
                time.sleep(0.05)
        yield


@contextlib.contextmanager
def operation_lock(directory: Path):
    """Fail fast on duplicate work."""
    from .tool_diagnostics import OperationInProgress

    with contextlib.ExitStack() as lock:
        try:
            lock.enter_context(file_lock(directory / ".operation.lock", timeout_sec=0))
        except TimeoutError as exc:
            raise OperationInProgress("Concurrent cache operation.") from exc
        yield


class AnalysisCache:
    """Persists video analysis reports and supports chunked reading for long videos."""

    def __init__(self, cache_dir: Path) -> None:
        self.cache_dir = cache_dir

    def entry_dir(self, cache_key: str) -> Path:
        key = (cache_key or "").strip()
        if not key or not all(ch.isalnum() or ch in "_-" for ch in key) or not (8 <= len(key) <= 64):
            raise ValueError(f"Invalid cache_key format: {cache_key!r}")
        return self.cache_dir / key

    def report_json_path(self, cache_key: str) -> Path:
        return self.entry_dir(cache_key) / "report.json"

    def report_md_path(self, cache_key: str) -> Path:
        return self.entry_dir(cache_key) / "report.md"

    def save(self, report: VideoAnalysisReport) -> tuple[Path, Path]:
        target_dir = self.entry_dir(report.cache_key)
        target_dir.mkdir(parents=True, exist_ok=True)
        lock_path = target_dir / ".os-lock"
        json_path = self.report_json_path(report.cache_key)
        md_path = self.report_md_path(report.cache_key)

        with file_lock(lock_path):
            tmp_json = json_path.with_suffix(".json.tmp")
            data = {"schema_version": CACHE_SCHEMA_VERSION, **report.to_dict()}
            if report.engine_used.startswith("gemini:"):
                data["raw_model_output"] = report.raw_model_output
            tmp_json.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
            tmp_json.replace(json_path)

            tmp_md = md_path.with_suffix(".md.tmp")
            tmp_md.write_text(report.render_markdown(), encoding="utf-8")
            tmp_md.replace(md_path)

        return json_path, md_path

    def load(self, cache_key: str, *, allow_legacy: bool = False) -> VideoAnalysisReport | None:
        json_path = self.report_json_path(cache_key)
        if not json_path.is_file():
            return None
        payload = json.loads(json_path.read_bytes())
        return self._decode(cache_key, payload, allow_legacy)

    @staticmethod
    def _decode(cache_key, payload, allow_legacy):
        versions = (3, CACHE_SCHEMA_VERSION) if allow_legacy else (CACHE_SCHEMA_VERSION,)
        if (not isinstance(payload, dict) or payload.get("schema_version") not in versions
                or payload.get("cache_key") != cache_key):
            return None
        meta = VideoMetadata(**payload["metadata"])
        segments = [
            TimelineSegment(
                start_sec=float(s["start_sec"]),
                end_sec=float(s["end_sec"]),
                visual=s.get("visual", ""),
                dialogue=s.get("dialogue", ""),
                bgm_and_audio=s.get("bgm_and_audio", ""),
                sync_notes=s.get("sync_notes", ""),
                inference_notes=s.get("inference_notes", ""),
                tags=list(s.get("tags", [])),
                time_validation=s.get("time_validation"),
            )
            for s in payload.get("segments", [])
        ]
        events = [
            AudioPeak(
                start_sec=float(e["start_sec"]),
                end_sec=float(e["end_sec"]),
                rms_db=float(e["rms_db"]),
                kind=e["kind"],
                note=e.get("note", ""),
            )
            for e in payload.get("audio_events", [])
        ]
        report = VideoAnalysisReport(
            cache_key=payload["cache_key"],
            source=payload["source"],
            engine_used=payload["engine_used"],
            detail=payload.get("detail"),
            summary=payload.get("summary", ""),
            music_overview=payload.get("music_overview", ""),
            metadata=meta,
            segments=segments,
            audio_events=events,
            warnings=list(payload.get("warnings", [])),
            media_resolution=payload.get("media_resolution", ""),
            video_fps=float(payload.get("video_fps", 0.0) or 0.0),
            clip_window=payload.get("clip_window", ""),
            capability_scope=payload.get("capability_scope", ""),
            analysis_capture=payload.get("analysis_capture", {}),
            raw_model_output=payload.get("raw_model_output", ""),
        )

        if payload["schema_version"] == 3:
            report.warnings.append("Legacy report read by ID. Media identity and timeline have not been reverified.")
        # Re-evaluate earlier v4 native failures in memory only, with the saved scope and diagnostic ID.
        capture = report.analysis_capture
        check = capture.get("timeline_validation") or {}
        if (payload["schema_version"] == 4 and check.get("status") == "invalid"
                and check.get("basis") == "model_response" and check.get("scope")
                and not capture.get("adaptive_segments") and "unverified_chapters" not in capture
                and (items := _model_chapters(report.raw_model_output))):
            report.segments, revised = native_chapters(items, check["duration_sec"], *check["scope"])
            revised["timeline_validation"]["diagnostic_id"] = check["diagnostic_id"]
            capture.update(revised)
        from .adaptive import usable_report
        return report if usable_report(report) else None

    def history(self, kind, source, *, offset=0, local_binding=None):
        """Discover saved reports without relaxing the exact analysis cache key."""
        target = history_url(source) if kind == "url" else source
        matches = []
        # A configured root may itself be a symlink or Windows junction.
        # Keep the expected path below it lexical so a redirected entry cannot match.
        root = self.cache_dir.resolve()
        for path in root.glob("*/report.json"):
            try:
                key = path.parent.name
                relative = self.report_json_path(key).relative_to(self.cache_dir)
                if path.parent.is_symlink() or path.is_symlink():
                    continue
                try:
                    resolved = path.resolve(strict=True)
                except RuntimeError:  # Symlink loop on older Python versions.
                    continue
                if resolved != root / relative:
                    continue
                payload = json.loads(path.read_bytes())
                saved = payload["source"]
                if kind == "url":
                    if not is_url(saved) or history_url(saved) != target:
                        continue
                elif kind == "upload":
                    if saved != target:
                        continue
                elif not local_binding or payload["analysis_capture"].get("local_binding") != local_binding:
                    continue
                report = self._decode(key, payload, True)
                if report is None:
                    continue
                capture = report.analysis_capture
                check = capture.get("timeline_validation") or {}
                content = report_content(report)
                receipts = capture.get("requests") or [{}]
                profile = receipts[0].get("profile")
                saved_at = datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)
                matches.append({
                    "cache_key": key, "saved_at": saved_at.isoformat(),
                    "engine": report.engine_used.partition(":")[0],
                    "model": report.engine_used.removeprefix("gemini:") if report.engine_used.startswith("gemini:") else None,
                    "api_profile": profile if profile in ("free", "paid") else None,
                    "video_fps": report.video_fps or None,
                    "scope_sec": capture.get("scope") or check.get("scope"),
                    "clip_window": report.clip_window or None,
                    "coverage_complete": content.get("analysis_coverage", {}).get("complete"),
                    "timeline_verified": content.get("analysis_status", {}).get("timeline_verified"),
                })
            except (OSError, ValueError, TypeError, KeyError, AttributeError, IndexError, OverflowError, RecursionError):
                # A damaged or concurrently removed entry must not break unrelated probes.
                continue
        matches.sort(key=lambda item: (item["saved_at"], item["cache_key"]), reverse=True)
        end = offset + 10
        return {"cached_reports": matches[offset:end], "cached_report_count": len(matches),
                "next_history_offset": end if end < len(matches) else None}

    def read_chunk(self, cache_key: str, start_sec: float | None, end_sec: float | None) -> dict[str, Any]:
        report = self.load(cache_key, allow_legacy=True)
        if report is None:
            raise KeyError(f"No cached video analysis found for cache_key={cache_key!r}")
        capture = report.analysis_capture
        check = capture.get("timeline_validation")
        requested = None
        if start_sec is not None and end_sec is not None:
            requested = tuple(sorted((start_sec, end_sec)))
        coverage = capture.get("analysis_coverage")
        content = report_content(report, requested)
        invalid = check and check["status"] != "valid"
        metadata = report.metadata.to_dict()
        del metadata["source"]  # The tool already has a top-level source field.
        return {
            "cache_key": cache_key,
            "source": report.source,
            "engine_used": report.engine_used,
            "capability_scope": report.capability_scope,
            "metadata": metadata,
            "warnings": _report_warnings(report, check),
            "analysis_scope": capture.get("scope"),
            "source_analysis_elapsed_sec": capture.get("analysis_elapsed_sec"),
            "pending_usage": [{key: item.get(key) for key in (
                "ledger_status", "request_id", "response_id", "diagnostic_id", "ledger_diagnostic_id", "tokens",
            )} for item in capture.get("requests", []) if item.get("ledger_status") == "pending"],
            "requested_window": f"[{format_timestamp(requested[0])} - {format_timestamp(requested[1])}]" if requested else None,
            **({"timeline_validation": check} if check else {}),
            **({"analysis_coverage": coverage} if coverage is not None else {}),
            **content,
            "segment_count": len(content["segments"]),
            "audio_events": [e.to_dict() for e in report.audio_events
                             if invalid or requested is None or (e.end_sec >= requested[0] and e.start_sec <= requested[1])],
            **({"summary": report.summary, "music_overview": report.music_overview} if invalid or requested is None else {}),
        }


def _model_chapters(raw):
    from .engines import _extract_json_object

    if raw:
        try:
            parsed = _extract_json_object(raw)
        except ValueError:
            return []
        if isinstance(parsed, dict) and isinstance(parsed.get("segments"), list):
            return parsed["segments"]
    return []


def report_content(report, requested=None):
    """Filter trusted rows by time and untimed window content by physical bounds."""
    from .adaptive import saved_window_responses, usable_report, window_time_usable

    def overlaps(left, right):
        if requested is None:
            return True
        start, end = requested
        return right > start and (left < end or (start == end and left == start))

    capture = report.analysis_capture
    check = capture.get("timeline_validation")
    valid = not check or check["status"] == "valid"
    windows = capture.get("adaptive_segments", [])
    rows = report.segments
    unverified, raw = [], ""
    if windows:
        responses = saved_window_responses(report)
        originals = []
        if not valid:
            trusted = [(w["start"], w["end"]) for w in windows if window_time_usable(w)]
            rows = [row for row in rows if any(row_in_window(row, *bounds) for bounds in trusted)]
            trusted_rows = {id(row) for row in rows}
            unlocated = [row for row in report.segments if id(row) not in trusted_rows]
            if unlocated:
                unverified.append({"window": None, "chapters": untimed_chapters(unlocated, "TIMELINE_INVALID")})
        for window in windows:
            bounds = (window["start"], window["end"])
            if not overlaps(*bounds):
                continue
            original = responses.get(bounds)
            chapters = window.get("unverified_chapters", [])
            if chapters:
                unverified.append({"window": list(bounds), "chapters": chapters})
            if original and (chapters or not valid or not window_time_usable(window)):
                originals.append({"start_sec": bounds[0], "end_sec": bounds[1], "raw": original})
        if originals:
            raw = json.dumps(originals, ensure_ascii=False)
    elif capture.get("unverified_chapters") or (check and check["status"] == "partial"):
        raw = report.raw_model_output
        if chapters := capture.get("unverified_chapters"):
            unverified.append({"window": None, "chapters": chapters})
    elif not valid:
        raw = report.raw_model_output
        original_rows = _model_chapters(raw) or rows
        if chapters := untimed_chapters(original_rows, "DURATION_UNVERIFIED" if check["status"] == "unverified" else "TIMELINE_INVALID"):
            unverified.append({"window": None, "chapters": chapters})
        rows = []
    elif not rows and report.raw_model_output:
        # Older plain-text reports may lack a timeline_validation record.
        raw = report.raw_model_output

    def matches(row):
        if requested is None:
            return True
        if windows or capture.get("analysis_coverage") is not None:
            return overlaps(row.start_sec, row.end_sec)
        start, end = requested
        return row.end_sec >= start and row.start_sec <= end

    scope = check.get("scope") if check else None
    state = {}
    if check and report.engine_used.startswith("gemini:"):
        coverage = capture.get("analysis_coverage")
        if not windows or not valid:
            gaps = uncovered_ranges(rows, *scope) if scope else []
            coverage = {"complete": bool(scope and rows and not gaps), "unanalyzed_ranges": gaps}
        failed = sum(w.get("status") == "failed" for w in windows)
        available = usable_report(report)
        verified = valid and all(window_time_usable(w) and not w.get("unverified_chapters")
                                 for w in windows if w.get("status") != "failed")
        state["analysis_status"] = {
            "content_available": available,
            "content_completed": available and not failed,
            "timeline_verified": verified,
            "failed_windows": failed,
            "partial": not verified or not (coverage and coverage["complete"]) or bool(failed),
        }
        if coverage is not None:
            state["analysis_coverage"] = coverage
    return {"segments": [row.to_dict() for row in rows if matches(row)], **state,
            **({"unverified_chapters": unverified} if unverified else {}),
            **({"raw_model_output": raw} if raw else {})}


def report_json(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def report_page(chunk, selection, limit, cursor):
    """Page the authorized view. Paths refer to the selected report, offsets to Unicode text."""
    text = report_json(chunk)
    if not limit or len(text) <= limit:
        if cursor is not None:
            raise ValueError("Report, range or safe view changed. Restart without cursor.")
        return chunk
    key = chunk["cache_key"]
    digest = hashlib.sha256((report_json([selection, limit]) + text).encode()).hexdigest()

    def marker(index, offset):
        position = f"{index}.{offset}"
        return position + "." + hashlib.sha256((digest + position).encode()).hexdigest()

    start = offset = 0
    if cursor is not None:
        fields = cursor.split(".")
        if len(fields) != 3 or not all(x.isdecimal() for x in fields[:2]) or cursor != marker(*fields[:2]):
            raise ValueError("Report, range or safe view changed. Restart without cursor.")
        start, offset = map(int, fields[:2])

    page = {"cache_key": key, "items": [], "next_cursor": marker(len(text), len(text))}
    budget = limit - len(report_json(page))

    def fields_of(path, value):
        # Keep whole chapters and nested metadata together whenever a fresh page can fit them.
        item = {"path": path, "value": value}
        if (path != ["segments"] or not value) and len(report_json(item)) <= budget:
            yield item
        elif value and isinstance(value, (dict, list)):
            for k, v in (value.items() if isinstance(value, dict) else enumerate(value)):
                yield from fields_of([*path, k], v)
        elif isinstance(value, str) and value:
            yield {"path": path, "text": value, "length": len(value)}
        else:
            raise ValueError("Inline setting too small for a report field. Use legacy content_offset=0.")

    records = (item for name, value in chunk.items() if name != "cache_key"
               for item in fields_of([name], value))
    remaining = budget
    for index, item in enumerate(records):
        if index < start:
            continue
        if "text" in item:
            value = item["text"]
            if offset >= len(value):
                raise ValueError("Invalid report text offset.")
            if page["items"]:
                page["next_cursor"] = marker(index, offset)
                return page
            item.update(offset=offset, text="")
            capacity = budget - len(report_json(item))
            # Escapes consume space on the wire, but never become part of the text offsets.
            lo, hi = offset, min(len(value), offset + capacity)
            while lo < hi:
                mid = (lo + hi + 1) // 2
                if len(report_json(value[offset:mid])) - 2 <= capacity:
                    lo = mid
                else:
                    hi = mid - 1
            if lo == offset:
                raise ValueError("Inline setting too small for text. Use legacy content_offset=0.")
            item["text"] = value[offset:lo]
            if lo < len(value):
                page["items"].append(item)
                page["next_cursor"] = marker(index, lo)
                return page
            offset = 0
        elif offset:
            raise ValueError("Unexpected offset for a complete field.")
        size = len(report_json(item))
        if size > remaining:
            page["next_cursor"] = marker(index, 0)
            return page
        page["items"].append(item)
        remaining -= size + 1
    if not page["items"]:
        raise ValueError("Cursor outside this report selection.")
    page["next_cursor"] = None
    return page


def _report_warnings(report, check):
    warnings = list(report.warnings)
    if check and check["status"] != "valid":
        warnings.append(notice(check))
    return warnings


def format_report_for_context(
    report: VideoAnalysisReport,
    *,
    md_path: Path,
    inline_char_limit: int | None,
    expose_host_paths: bool = True,
) -> dict[str, Any]:
    """Return full Markdown inline when short, or spill to disk with a chapter index when long."""
    check = report.analysis_capture.get("timeline_validation")
    warnings = _report_warnings(report, check)
    content = report_content(report)
    coverage = content.get("analysis_coverage", report.analysis_capture.get("analysis_coverage"))
    coverage_field = {"analysis_coverage": coverage} if coverage is not None else {}
    if "analysis_status" in content:
        coverage_field["analysis_status"] = content["analysis_status"]
    include_content = bool((check and check["status"] != "valid")
                           or content.get("unverified_chapters") or content.get("raw_model_output"))
    report_ref = str(md_path) if expose_host_paths else f"cache:{report.cache_key}/report.md"
    full_md = report.render_markdown()

    content_size = len(full_md) + (len(json.dumps(content, ensure_ascii=False)) if include_content else 0)
    if inline_char_limit is None or content_size <= inline_char_limit:
        return {
            "spilled_to_disk": False,
            **coverage_field,
            **(content if include_content else {}),
            "cache_key": report.cache_key,
            "source": report.source,
            "report_path": report_ref,
            "engine_used": report.engine_used,
            "media_resolution": report.media_resolution,
            "video_fps": report.video_fps,
            "clip_window": report.clip_window,
            "capability_scope": report.capability_scope,
            "markdown": full_md,
            "warnings": warnings,
        }

    index_lines = [
        "# Video Analysis Index",
        f"Full report: {report_ref}",
        f"Use read_timeline_chunk(cache_key='{report.cache_key}') to read the report in pages.",
    ]
    if include_content:
        index_lines.append("Unverified chapters can be read in report order without supplying timestamps.")
    if coverage is not None and not coverage["complete"]:
        index_lines.append("Incomplete timeline coverage. See analysis_coverage.")
    if check and check["status"] != "valid":
        index_lines.append(notice(check))
    elif report.segments:
        index_lines.append(f"## Timeline Index ({len(report.segments)} segments)")
        for seg in report.segments:
            snippet = " | ".join(p for p in (seg.visual, seg.dialogue, seg.bgm_and_audio) if p)
            line = f"- {seg.time_range}: {snippet[:100]}"
            if sum(map(len, index_lines)) + len(index_lines) + len(line) > inline_char_limit:
                break
            index_lines.append(line)

    return {
        "spilled_to_disk": True,
        **coverage_field,
        "full_char_count": content_size,
        "cache_key": report.cache_key,
        "source": report.source,
        "report_path": report_ref,
        "engine_used": report.engine_used,
        "media_resolution": report.media_resolution,
        "video_fps": report.video_fps,
        "clip_window": report.clip_window,
        "capability_scope": report.capability_scope,
        "markdown": "\n".join(index_lines) + "\n",
        "warnings": warnings,
    }

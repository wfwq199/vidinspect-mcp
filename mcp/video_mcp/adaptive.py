"""Plan and analyze physical video windows."""

from __future__ import annotations

from dataclasses import dataclass
import json
import math
from pathlib import Path
import re
import subprocess
from tempfile import TemporaryDirectory

from .gemini_diagnostics import GeminiRequestError
from .gemini_profiles import ProfileError
from .media import compute_sample_timestamps
from .processes import run_media_command
from .tool_diagnostics import stage, tool_error

CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)

WIDTH, HEIGHT, MOTION_FPS = 64, 36, 6
FRAME_BYTES = WIDTH * HEIGHT
SCENE_PTS = re.compile(r"\bpts_time:([-+.0-9eE]+)")


class SamplingError(ValueError):
    """A media or sampling problem that can safely be displayed."""


@dataclass(frozen=True)
class Segment:
    start: float
    end: float
    fps: float

    @property
    def frames(self) -> int:
        return math.ceil(round((self.end - self.start) * self.fps, 8))


def run_ffmpeg(ffmpeg: str, options: list[str]) -> subprocess.CompletedProcess:
    command = [ffmpeg, "-nostdin", "-hide_banner", *options]
    try:
        result = run_media_command(command, text=False, creationflags=CREATE_NO_WINDOW)
    except FileNotFoundError as exc:
        raise SamplingError("FFmpeg was not found.") from exc
    if result.returncode:
        raise SamplingError(f"FFmpeg media processing failed (exit code {result.returncode}).")
    return result


def scene_and_motion(ffmpeg: str, source: Path, start: float, end: float) -> tuple[list[float], dict[float, float]]:
    """Return source-time cuts and a motion peak (window-relative seconds to score) for each second."""
    # Beyond a normal two-minute window, scale only a fast luma preview for scene scoring.
    # Keep every decoded PTS: even one-frame inserts can otherwise fall between samples.
    scene_scale = ":flags=fast_bilinear,format=gray" if end - start > 120 else ""
    # Keep the first frame in the cut branch so FFmpeg can open the null output on static clips.
    # Round motion ticks up so seeking to a peak does not land before its preview frame.
    filters = (
        "[0:v:0]split[scene][preview];"
        rf"[scene]scale=160:-2{scene_scale},select=eq(n\,0)+gt(scene\,0.30),showinfo=checksum=0[cuts];"
        f"[preview]fps={MOTION_FPS}:start_time=0:round=up,scale={WIDTH}:{HEIGHT},format=gray[motion]"
    )
    scan = run_ffmpeg(ffmpeg, [
        "-loglevel", "info", "-nostats", "-protocol_whitelist", "file,pipe",
        "-ss", f"{start:.6f}", "-t", f"{max(end - start, 1 / MOTION_FPS):.6f}", "-i", str(source),
        "-an", "-filter_complex", filters,
        "-map", "[motion]", "-threads", "1", "-f", "rawvideo", "pipe:1",
        "-map", "[cuts]", "-fps_mode", "vfr", "-f", "null", "-",
    ])
    detected = SCENE_PTS.findall(scan.stderr.decode("utf-8", "replace"))[1:]
    cuts = [
        round(start + point, 3) for raw in detected
        if math.isfinite(point := float(raw)) and 0 < point < end - start
    ]
    preview = scan.stdout
    peaks: dict[int, tuple[float, float]] = {}
    previous = None
    for index in range(len(preview) // FRAME_BYTES):
        frame = preview[index * FRAME_BYTES:(index + 1) * FRAME_BYTES]
        if previous is not None:
            score = sum(abs(first - second) for first, second in zip(previous, frame)) / (255 * FRAME_BYTES)
            second = index // MOTION_FPS
            if score > peaks.get(second, (0.0, 0.0))[1]:
                peaks[second] = (index / MOTION_FPS, score)
        previous = frame
    return cuts, dict(peaks.values())


def zoom_sample_timestamps(
    ffmpeg: str, source: Path, start: float, end: float, sample_end: float, count: int,
) -> tuple[list[float], list[float]]:
    """Choose cut frames, separated motion peaks and frames in the largest gaps."""
    if math.isclose(start, end):
        return compute_sample_timestamps(start, sample_end, count), []

    cuts, motion = scene_and_motion(ffmpeg, source, start, end)
    cuts = sorted({cut for cut in cuts if start < cut < min(end, sample_end)})
    peaks = [
        start + offset for offset, score in sorted(motion.items(), key=lambda peak: -peak[1])
        if score >= 0.002 and start < start + offset < sample_end
    ]
    if math.isclose(start, sample_end) or not (cuts or peaks):
        return compute_sample_timestamps(start, sample_end, count), cuts

    # Seeking takes the first frame at or after the requested time. Account for
    # the millisecond rounding of cuts so even a single-frame insert is reachable.
    # Prefer the settled side of a cut burst when the requested frame spacing
    # is much wider than the burst. Keep every cut in the returned metadata.
    cut_spacing = min(0.1, (end - start) / (16 * count))
    scenes = {
        max(start, cut - 0.000501): next_cut - cut
        for cut, next_cut in zip(cuts, [*cuts[1:], end])
        if next_cut == end or next_cut - cut >= cut_spacing
    }
    points = {start} if count > 1 else set()
    # Leave room to split the largest time gaps even when cuts or motion are abundant.
    content_budget = count - (max(1, count // 6) if count > 2 else 0)
    scene_budget = content_budget - int(bool(peaks) and count > 3)
    if len(scenes) <= scene_budget - len(points):
        points.update(scenes)
    else:
        while scenes and len(points) < scene_budget:
            anchors = points | {start, end}
            point = max(scenes, key=lambda ts: (
                min(abs(ts - anchor) for anchor in anchors) / math.sqrt(max(1.0, scenes[ts]))
            ))
            points.add(point)
            del scenes[point]

    motion_budget = min(max(1, count // 3), content_budget - len(points))
    min_spacing = (end - start) / (2 * count)
    for peak in peaks:
        if motion_budget <= 0:
            break
        if all(abs(peak - point) >= min_spacing for point in points):
            points.add(peak)
            motion_budget -= 1

    for _ in range(count - len(points)):
        ordered = sorted([start, *points, sample_end])
        left, right = max(zip(ordered, ordered[1:]), key=lambda gap: gap[1] - gap[0])
        points.add((left + right) / 2)
    return sorted(points), cuts


def encode_clip(ffmpeg: str, source: Path, work: Path, index: int, chunk: Segment) -> Path:
    target = work / f"segment-{index:02}.mp4"
    run_ffmpeg(ffmpeg, [
        "-loglevel", "error", "-y", "-protocol_whitelist", "file,pipe", "-ss", f"{chunk.start:.6f}", "-i", str(source),
        "-t", f"{chunk.end-chunk.start:.6f}", "-map", "0:v:0", "-map", "0:a:0?",
        "-pix_fmt", "yuv420p", "-c:v", "libx264",
        "-preset", "veryfast", "-crf", "22", "-c:a", "aac", "-movflags", "+faststart", str(target),
    ])
    return target


def segmentation_file(engine, source):
    from .cache import is_url
    from .url_fetcher import download_video, shared_media_dir

    settings = engine.settings
    return (download_video(
        source, shared_media_dir(settings.cache_dir, source), ytdlp_bin=settings.ytdlp_bin,
        cookies_from_browser=settings.ytdlp_cookies_from_browser, runner=engine.runner,
    ) if is_url(source) else Path(source))


def segmentation_media(engine, source):
    from .media import probe_video

    local = segmentation_file(engine, source)
    return local, probe_video(local, ffprobe_bin=engine.settings.ffprobe_bin, runner=engine.runner)


def segment_plan(duration, start_sec, end_sec, width, fps):
    start = start_sec or 0.0
    end = min(duration, end_sec) if end_sec is not None else duration
    if not 0 <= start < end:
        raise SamplingError("Fixed video segmentation requires a valid time interval.")
    return [Segment(start + offset, end if offset + width >= end - start else start + offset + width, fps)
            for offset in range(0, math.ceil(end - start), width)]


def has_description(text, *, dialogue=False):
    # A spoken number is content. Timecodes, seconds and punctuation alone are not.
    if not isinstance(text, str):
        return False
    if dialogue and re.fullmatch(r"[+-]?\d+[.,]\d+|\d{1,4}[-/.]\d{1,2}[-/.]\d{1,4}", text.strip()):
        return True
    return text.strip().isdecimal() or bool(re.search(r"[^\W\d_]", re.sub(r"\d+(?:\.\d+)?s\b", "", text)))


def described(item):
    return isinstance(item, dict) and any(has_description(item.get(field), dialogue=field == "dialogue") for field in
        ("visual", "dialogue", "bgm_and_audio", "sync_notes", "inference_notes"))


def response_content(raw):
    from .engines import _extract_json_object

    # Unwrap only for validation. Keep the original reply intact in the report or failure receipt.
    if fence := re.fullmatch(r"```(?:json)?(.*)```", raw.strip(), re.I | re.S):
        raw = fence[1].strip()
    try:
        parsed = _extract_json_object(raw)
    except ValueError:
        try:
            value = json.loads(raw)
        except ValueError:
            return [], has_description(raw)
        # Non-report JSON can carry text, but does not establish a verified timeline.
        if isinstance(value, list):
            return [], any(has_description(item) or described(item) or
                           (isinstance(item, dict) and _report_content(item)[1]) for item in value)
        return [], has_description(value)
    return _report_content(parsed)


def _report_content(parsed):
    items = parsed.get("segments")
    items = items if isinstance(items, list) else []
    return items, any(has_description(parsed.get(name)) for name in ("summary", "music_overview")) or any(
        described(item) for item in items)


def usable_report(report):
    if not report.engine_used.startswith("gemini:"):
        return True
    windows = report.analysis_capture.get("adaptive_segments")
    if windows:
        originals = saved_window_responses(report)
        return any(w.get("status") in ("complete", "partial") and
                   response_content(originals.get((w["start"], w["end"]), ""))[1] for w in windows)
    if report.raw_model_output:
        return response_content(report.raw_model_output)[1]
    return (has_description(report.summary) or has_description(report.music_overview)
            or any(described(vars(row)) for row in report.segments))


def empty_response_error():
    exc = ValueError("Gemini returned no analysis content. Timestamps alone are not a description.")
    exc.video_stage = "timeline_validation"
    return {**json.loads(tool_error(exc)), "error_code": "EMPTY_MODEL_RESPONSE"}


def retain_window_chapters(window, raw, duration):
    from .timeline import uncovered_ranges, validate, window_chapters

    items, has_content = response_content(raw)
    start, end = window["start"], window["end"]
    physical_duration = window["clip_validation"].get("duration_sec") or 0.0
    rows, unverified = window_chapters(items, start, physical_duration, end - start,
                                       clip_fps=window.get("clip_fps", 0))
    rows = [row for row in rows if described(vars(row))]
    gaps = uncovered_ranges(rows, start, end)
    calibrated = sum(row.time_validation["status"] == "calibrated" for row in rows)
    window["timeline_validation"] = validate(rows, duration, start, end)
    window["unverified_chapters"] = unverified
    window["calibrated_chapters"] = calibrated
    if rows:
        window["status"] = "partial" if gaps or unverified else "complete"
    else:
        window["status"] = "partial" if has_content else "failed"
        if not has_content:
            window["error"] = empty_response_error()
    return rows


def saved_window_responses(report):
    """Index the original model text by the recorded physical bounds."""
    if not report.analysis_capture.get("adaptive_segments"):
        return {}
    try:
        records = json.loads(report.raw_model_output or "[]")
    except ValueError:
        return {}
    if not isinstance(records, list):
        return {}
    return {(record["start_sec"], record["end_sec"]): record["raw"] for record in records
            if isinstance(record, dict) and record.get("raw") and "start_sec" in record and "end_sec" in record}


def window_time_usable(window):
    return window.get("timeline_validation", {}).get("status") == "valid"


def analyze_adaptively(engine, source, work_dir, *, analysis, model, focus, start_sec, end_sec,
                       request_receipts, selected_window=None, source_stamp=None, **analysis_args):
    from .timeline import uncovered_ranges, validate

    settings = engine.settings
    work_dir.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="adaptive-", dir=work_dir) as scratch:
        work = Path(scratch)
        local, metadata = segmentation_media(engine, source)
        fps = analysis["video_fps"]
        if selected_window is None:
            plan = segment_plan(metadata.duration_sec, start_sec, end_sec, analysis["segment_duration_sec"], fps)
        else:
            if selected_window.end > metadata.duration_sec:
                raise SamplingError("Media duration changed after preparing the analysis plan.")
            plan = [selected_window]
        start, end = plan[0].start, plan[-1].end

        parts, timeline, summaries, audio, warnings = [], [], [], [], []
        originals = []
        profile = analysis_args.get("profile")
        profile_name = profile.name if profile else None
        report = first_error = None
        for index, chunk in enumerate(plan):
            window = {"start": chunk.start, "end": chunk.end, "fps": chunk.fps,
                      "profile": profile_name, "model": model, "tokens": None,
                      "media_resolution": analysis_args.get("media_resolution"),
                      "thinking_level": analysis_args.get("thinking_level"), "estimated_cost_usd": None}
            parts.append(window)
            receipt_count = len(request_receipts)
            try:
                with stage("media_processing"):
                    clip = encode_clip(settings.ffmpeg_bin, local, work, index, chunk)
                    if source_stamp:
                        from .cache import media_stamp
                        from .tool_diagnostics import WindowPlanError
                        if media_stamp(local) != source_stamp:
                            raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "Media changed while preparing the clip.")
                part = engine.analyze(
                    str(clip), work_dir=work, video_fps=chunk.fps, model=model,
                    focus=focus, request_receipts=request_receipts, clip_timecodes=True, **analysis_args,
                )
            except (SamplingError, OSError, ProfileError) as exc:
                if selected_window is not None:
                    raise
                first_error = first_error or exc
                window.update(status="failed", error=json.loads(tool_error(exc)))
                if isinstance(exc, ProfileError) and (
                    not isinstance(exc, GeminiRequestError) or exc.code in {401, 403, 429}
                ):
                    break
                continue

            if len(request_receipts) > receipt_count:
                receipt = request_receipts[-1]
                receipt["source_window_sec"] = [chunk.start, chunk.end]
                for field in ("tokens", "model_version", "estimated_cost_usd", "elapsed_sec", "diagnostic_id"):
                    window[field] = receipt.get(field)

            report = report or part
            warnings.extend(part.warnings)
            originals.append({"start_sec": chunk.start, "end_sec": chunk.end, "raw": part.raw_model_output})
            window["clip_fps"] = part.metadata.fps
            window["clip_validation"] = part.analysis_capture["timeline_validation"]
            timeline.extend(retain_window_chapters(window, part.raw_model_output, metadata.duration_sec))
            if window["status"] == "failed":
                continue
            summaries.append(f"{chunk.start:g}–{chunk.end:g}s: {part.summary}")
            if part.music_overview:
                audio.append(f"{chunk.start:g}–{chunk.end:g}s: {part.music_overview}")

        if report is None:
            assert first_error is not None
            raise first_error
        check = validate(timeline, metadata.duration_sec, start, end,
                         basis="adaptive_model_responses")
        missing = uncovered_ranges(timeline, start, end)
        if missing:
            ranges = ", ".join(f"{left:.3f}–{right:.3f}" for left, right in missing)
            warnings.append(f"Partial analysis. Unanalyzed or unreported ranges in seconds: {ranges}.")
        report.raw_model_output = json.dumps(originals, ensure_ascii=False)
        report.source = source
        metadata.source = source
        report.metadata = metadata
        report.segments = timeline
        report.summary = "\n\n".join(summaries)
        report.music_overview = "\n".join(audio)
        report.warnings = warnings
        report.video_fps = fps
        report.clip_window = f"{start:g}s-{end:g}s"
        report.analysis_capture.update(timeline_validation=check, adaptive_segments=parts,
                                       analysis_coverage={"complete": check["status"] == "valid" and not missing,
                                                          "unanalyzed_ranges": missing},
                                       estimated_frames=sum(chunk.frames for chunk in plan), scope=[start, end])
        return report

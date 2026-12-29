"""Core data structures and timestamp formatting helpers."""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any


def format_timestamp(seconds: float) -> str:
    """Format seconds as MM:SS or HH:MM:SS."""
    total = max(0, int(round(seconds)))
    hours, rem = divmod(total, 3600)
    minutes, secs = divmod(rem, 60)
    if hours > 0:
        return f"{hours:02d}:{minutes:02d}:{secs:02d}"
    return f"{minutes:02d}:{secs:02d}"


def frame_timecode(seconds: float) -> str:
    """Millisecond label for display only. Frame selection uses the decoded PTS."""
    whole, millis = divmod(round(abs(seconds) * 1000), 1000)
    return ("-" if seconds < 0 else "") + format_timestamp(whole) + (f".{millis:03d}" if millis else "")


def parse_timestamp(value: str | int | float, *, exact=False) -> float:
    """Parse non-negative seconds or HH:MM:SS / MM:SS."""
    from .timeline import model_seconds

    try:
        seconds = model_seconds(value, exact=exact)
    except (ValueError, OverflowError):
        hint = " The native video offset must be representable without precision loss." if exact else ""
        raise ValueError("Use finite seconds or a valid MM:SS / HH:MM:SS timestamp." + hint) from None
    if seconds < 0:
        raise ValueError("Timestamp must be non-negative.")
    return seconds


@dataclass
class VideoMetadata:
    source: str
    source_type: str  # "local" | "url"
    title: str = ""
    duration_sec: float = 0.0
    width: int = 0
    height: int = 0
    fps: float = 0.0
    has_audio: bool = False
    audio_codec: str = ""
    video_codec: str = ""
    file_size_bytes: int = 0
    platform: str = "local"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class TimelineSegment:
    start_sec: float
    end_sec: float
    visual: str = ""
    dialogue: str = ""
    bgm_and_audio: str = ""
    sync_notes: str = ""
    inference_notes: str = ""
    tags: list[str] = field(default_factory=list)
    time_validation: dict[str, Any] | None = None

    @property
    def time_range(self) -> str:
        return f"[{format_timestamp(self.start_sec)} - {format_timestamp(self.end_sec)}]"

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        if self.time_validation is None:
            data.pop("time_validation")
        data["time_range"] = self.time_range
        return data


@dataclass
class AudioPeak:
    start_sec: float
    end_sec: float
    rms_db: float
    kind: str  # "peak" | "drop" | "silence" | "music_or_nonvocal"
    note: str = ""

    def to_dict(self) -> dict[str, Any]:
        data = asdict(self)
        data["time_range"] = f"[{format_timestamp(self.start_sec)} - {format_timestamp(self.end_sec)}]"
        return data


@dataclass
class VideoAnalysisReport:
    cache_key: str
    source: str
    engine_used: str
    detail: str | None
    summary: str
    music_overview: str
    metadata: VideoMetadata
    segments: list[TimelineSegment] = field(default_factory=list)
    audio_events: list[AudioPeak] = field(default_factory=list)
    warnings: list[str] = field(default_factory=list)
    raw_model_output: str = ""
    media_resolution: str = ""
    video_fps: float = 0.0
    clip_window: str = ""
    capability_scope: str = ""
    analysis_capture: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "cache_key": self.cache_key,
            "source": self.source,
            "engine_used": self.engine_used,
            **({"detail": self.detail} if self.detail is not None else {}),
            "media_resolution": self.media_resolution,
            "video_fps": self.video_fps,
            "clip_window": self.clip_window,
            "capability_scope": self.capability_scope,
            "analysis_capture": self.analysis_capture,
            "summary": self.summary,
            "music_overview": self.music_overview,
            "metadata": self.metadata.to_dict(),
            "segments": [seg.to_dict() for seg in self.segments],
            "audio_events": [ev.to_dict() for ev in self.audio_events],
            "warnings": list(self.warnings),
        }

    def render_markdown(self) -> str:
        meta_bits = [self.detail] if self.detail is not None else []
        if self.media_resolution:
            meta_bits.append(f"resolution={self.media_resolution}")
        if self.video_fps > 0:
            meta_bits.append(f"fps={self.video_fps:g}")
        if self.clip_window:
            meta_bits.append(f"window={self.clip_window}")
        duration = self.metadata.duration_sec
        duration_label = f"`{format_timestamp(duration)}` ({duration:.1f}s)" if duration > 0 else "Unknown"
        lines: list[str] = [
            f"# Video Analysis: {self.metadata.title or self.source}",
            f"- **Engine**: `{self.engine_used}` ({' | '.join(meta_bits)})",
            f"- **Duration**: {duration_label}",
            f"- **Resolution**: {self.metadata.width}x{self.metadata.height} @ {self.metadata.fps:.2f}fps",
            f"- **Audio**: {'yes (' + self.metadata.audio_codec + ')' if self.metadata.has_audio else 'no/unknown'}",
            f"- **Cache Key**: `{self.cache_key}`",
        ]
        if self.capability_scope:
            lines.append(f"- **Capability Scope**: `{self.capability_scope}`")
        lines.extend(
            [
                "",
                "## Summary",
                self.summary.strip() or "(No summary generated)",
                "",
                "## BGM & Audio Profile",
                self.music_overview.strip() or "(No BGM analysis available)",
                "",
                "## Timeline",
            ]
        )
        check = self.analysis_capture.get("timeline_validation")
        invalid = check and check["status"] != "valid"
        if invalid:
            from .timeline import notice
            lines.append(notice(check))
        if not self.segments:
            lines.append("_No timeline segments extracted._")
        else:
            for index, seg in enumerate(self.segments, 1):
                if invalid and check["status"] != "partial":
                    lines.append(f"### Chapter {index} (unverified time)")
                    lines.append(f"- **Recorded timestamps**: {seg.start_sec:g}, {seg.end_sec:g} seconds.")
                else:
                    lines.append(f"### {seg.time_range}")
                if seg.time_validation:
                    timing = seg.time_validation
                    lines.append(f"- **Time**: {timing['status']}. Model clip timestamps: {timing['original']}.")
                    if timing["status"] == "calibrated":
                        lines.append(f"- **Boundary calibration**: {timing['original_clip_seconds']} "
                                     f"→ {timing['adjusted_clip_seconds']} seconds in clip.")
                if seg.visual:
                    lines.append(f"- **Visual (Observed)**: {seg.visual}")
                if seg.dialogue:
                    lines.append(f"- **Dialogue (Observed)**: {seg.dialogue}")
                if seg.bgm_and_audio:
                    lines.append(f"- **BGM / Audio (Observed)**: {seg.bgm_and_audio}")
                if seg.sync_notes:
                    lines.append(f"- **Audio-Visual Sync (Inferred)**: {seg.sync_notes}")
                if seg.inference_notes:
                    lines.append(f"- **Model Inference / Interpretation**: {seg.inference_notes}")
                if seg.tags:
                    lines.append(f"- **Tags**: {', '.join(seg.tags)}")
                lines.append("")

        for window in self.analysis_capture.get("adaptive_segments") or [self.analysis_capture]:
            rejected = window.get("unverified_chapters", [])
            if rejected:
                scope = f" for window {window['start']:g}–{window['end']:g}s" if "start" in window else ""
                lines.append("## Unverified chapters" + scope)
            for item in rejected:
                timing = item["time_validation"]
                lines.append(f"- **Original clip timestamps**: {timing['original']} ({timing['reason']})")
                for field in ("visual", "dialogue", "bgm_and_audio", "sync_notes", "inference_notes", "tags"):
                    if item[field]:
                        lines.append(f"  - **{field}**: {item[field]}")

        if self.audio_events:
            lines.append("## Audio Energy & Dynamic Events")
            for ev in self.audio_events:
                rng = f"[{format_timestamp(ev.start_sec)} - {format_timestamp(ev.end_sec)}]"
                lines.append(f"- {rng} **{ev.kind}** ({ev.rms_db:.1f} dBFS): {ev.note}")
            lines.append("")

        if self.warnings:
            lines.append("## Warnings")
            for warn in self.warnings:
                lines.append(f"- {warn}")
            lines.append("")

        return "\n".join(lines).strip() + "\n"

"""Subtitle parsing (.srt, .vtt, Bilibili JSON) and ASR hallucination filtering."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

from .models import format_timestamp, parse_timestamp


@dataclass
class SubtitleCue:
    start_sec: float
    end_sec: float
    text: str
    flagged_hallucination: bool = False

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["time_range"] = f"[{format_timestamp(self.start_sec)} - {format_timestamp(self.end_sec)}]"
        return d


_TIME_RANGE_RE = re.compile(
    r"(?P<start>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{1,3})\s*-->\s*(?P<end>(?:\d{1,2}:)?\d{2}:\d{2}[.,]\d{1,3})"
)
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_HALLUCINATION_PHRASES = {
    "thanks for watching",
    "thank you for watching",
    "subscribe",
    "please subscribe",
    "subtitles by",
    "amara.org",
    "谢谢观看",
    "感谢观看",
    "请不吝点赞",
    "字幕由",
}


def _clean_cue_text(raw: str) -> str:
    text = _HTML_TAG_RE.sub("", raw)
    text = re.sub(r"\s+", " ", text).strip()
    return text


def parse_srt_or_vtt(content: str) -> list[SubtitleCue]:
    """Parse SRT or WebVTT content into normalized SubtitleCue entries."""
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    cues: list[SubtitleCue] = []
    idx = 0
    total = len(lines)

    while idx < total:
        line = lines[idx].strip()
        match = _TIME_RANGE_RE.search(line)
        if not match:
            idx += 1
            continue
        start_sec = parse_timestamp(match.group("start"))
        end_sec = parse_timestamp(match.group("end"))
        idx += 1
        text_lines: list[str] = []
        while idx < total and lines[idx].strip():
            text_lines.append(lines[idx].strip())
            idx += 1
        cleaned = _clean_cue_text(" ".join(text_lines))
        if cleaned:
            cues.append(SubtitleCue(start_sec=start_sec, end_sec=max(start_sec, end_sec), text=cleaned))
    return cues


def parse_bilibili_json(content: str) -> list[SubtitleCue]:
    """Parse Bilibili AI/CC JSON subtitle format ({'body': [{'from', 'to', 'content'}]})."""
    payload = json.loads(content)
    body = payload.get("body", []) if isinstance(payload, dict) else []
    cues: list[SubtitleCue] = []
    for item in body:
        if not isinstance(item, dict):
            continue
        text = _clean_cue_text(str(item.get("content", "")))
        if not text:
            continue
        start = max(0.0, float(item.get("from", 0.0)))
        end = max(start, float(item.get("to", start)))
        cues.append(SubtitleCue(start_sec=start, end_sec=end, text=text))
    return cues


def load_subtitle_file(path: Path) -> list[SubtitleCue]:
    """Load subtitles from .srt, .vtt, or .json files."""
    raw = path.read_text(encoding="utf-8", errors="replace")
    suffix = path.suffix.lower()
    if suffix == ".json":
        return parse_bilibili_json(raw)
    return parse_srt_or_vtt(raw)


def find_sidecar_subtitles(video_path: Path, *, allowed_dirs: tuple[Path, ...] = ()) -> list[Path]:
    """Discover permitted sidecars sharing the stem of a local video."""
    from .security import is_path_within_allowed_dirs

    if not video_path.parent.is_dir():
        return []
    stem = video_path.stem
    found: list[Path] = []
    for ext in (".srt", ".vtt", ".json"):
        direct = video_path.with_suffix(ext)
        if direct.is_file():
            found.append(direct)
        for candidate in sorted(video_path.parent.glob(f"{stem}.*{ext}")):
            if candidate not in found and candidate.is_file():
                found.append(candidate)
    return [path for path in found if is_path_within_allowed_dirs(path, allowed_dirs)]


def filter_asr_hallucinations(cues: list[SubtitleCue]) -> tuple[list[SubtitleCue], list[tuple[float, float]]]:
    """Detect common Whisper/ASR music-interval hallucinations and repetitive loops.

    Returns (cleaned_cues, nonvocal_or_music_gaps).
    """
    cleaned: list[SubtitleCue] = []
    flagged_ranges: list[tuple[float, float]] = []
    prev_norm = ""
    repeat_streak = 0

    for cue in cues:
        norm = cue.text.lower().strip(" .!?,~♪♫")
        duration = max(0.1, cue.end_sec - cue.start_sec)
        chars_per_sec = len(norm) / duration

        is_known_filler = norm in _HALLUCINATION_PHRASES or set(cue.text.strip()) <= {"♪", "♫", " ", "."}
        is_extreme_rate = chars_per_sec > 35.0 or (duration > 12.0 and len(norm) <= 4)

        if norm and norm == prev_norm:
            repeat_streak += 1
        else:
            repeat_streak = 0
        prev_norm = norm

        if is_known_filler or is_extreme_rate or repeat_streak >= 2:
            flagged_ranges.append((cue.start_sec, cue.end_sec))
            continue
        cleaned.append(cue)

    return cleaned, flagged_ranges


def slice_cues(cues: list[SubtitleCue], start_sec: float, end_sec: float) -> list[SubtitleCue]:
    """Return subtitle cues overlapping [start_sec, end_sec]."""
    return [c for c in cues if c.end_sec >= start_sec and c.start_sec <= end_sec]

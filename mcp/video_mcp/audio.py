"""Pure-Python audio loudness envelope, peak/drop, and non-vocal interval analyzer."""

from __future__ import annotations

import math
import struct
import wave
from pathlib import Path
from typing import Any

from .models import AudioPeak, format_timestamp
from .subtitles import SubtitleCue


def _rms_to_dbfs(rms: float, max_val: float = 32768.0) -> float:
    if rms <= 1e-9:
        return -96.0
    return max(-96.0, 20.0 * math.log10(rms / max_val))


def analyze_wav_envelope(
    wav_path: Path,
    *,
    window_sec: float = 1.0,
    silence_threshold_db: float = -42.0,
    peak_delta_db: float = 6.0,
    subtitle_cues: list[SubtitleCue] | None = None,
) -> dict[str, Any]:
    """Compute per-window RMS energy, dynamic range, peaks/drops, and non-vocal music windows.

    Works on 16-bit PCM WAV files using only the Python standard library.
    """
    with wave.open(str(wav_path), "rb") as wf:
        sample_width = wf.getsampwidth()
        channels = wf.getnchannels()
        sample_rate = wf.getframerate()
        total_frames = wf.getnframes()

        if sample_width != 2:
            raise ValueError(f"Expected 16-bit PCM WAV (sampwidth=2), got {sample_width}")
        if sample_rate <= 0:
            raise ValueError("Invalid sample rate in WAV file")

        frames_per_window = max(1, int(round(sample_rate * window_sec)))
        windows: list[dict[str, float]] = []
        frame_offset = 0

        while frame_offset < total_frames:
            raw = wf.readframes(frames_per_window)
            if not raw:
                break
            sample_count = len(raw) // 2
            samples = struct.unpack(f"<{sample_count}h", raw)
            sum_sq = 0.0
            for s in samples:
                sum_sq += s * s
            rms = math.sqrt(sum_sq / max(1, sample_count))
            rms_db = _rms_to_dbfs(rms)
            actual_frames = sample_count // max(1, channels)
            start_s = frame_offset / sample_rate
            end_s = (frame_offset + actual_frames) / sample_rate
            windows.append({"start_sec": start_s, "end_sec": end_s, "rms_db": round(rms_db, 2)})
            frame_offset += actual_frames

    if not windows:
        return {
            "duration_sec": 0.0,
            "mean_db": -96.0,
            "max_db": -96.0,
            "dynamic_range_db": 0.0,
            "events": [],
            "music_overview": "Empty audio track.",
        }

    non_silent = [w["rms_db"] for w in windows if w["rms_db"] > silence_threshold_db]
    mean_db = sum(non_silent) / len(non_silent) if non_silent else -96.0
    max_db = max(w["rms_db"] for w in windows)
    min_active = min(non_silent) if non_silent else -96.0
    dynamic_range = max(0.0, max_db - min_active)

    events: list[AudioPeak] = []

    # 1. Detect contiguous silent spans (>= 2 windows).
    silence_start: float | None = None
    silence_end = 0.0
    silence_dbs: list[float] = []
    for w in windows:
        if w["rms_db"] <= silence_threshold_db:
            if silence_start is None:
                silence_start = w["start_sec"]
            silence_end = w["end_sec"]
            silence_dbs.append(w["rms_db"])
        else:
            if silence_start is not None and (silence_end - silence_start) >= window_sec * 1.9:
                events.append(
                    AudioPeak(
                        start_sec=silence_start,
                        end_sec=silence_end,
                        rms_db=round(sum(silence_dbs) / len(silence_dbs), 1),
                        kind="silence",
                        note="Quiet pause or audio blackout",
                    )
                )
            silence_start = None
            silence_dbs = []
    if silence_start is not None and (silence_end - silence_start) >= window_sec * 1.9:
        events.append(
            AudioPeak(
                start_sec=silence_start,
                end_sec=silence_end,
                rms_db=round(sum(silence_dbs) / len(silence_dbs), 1),
                kind="silence",
                note="Quiet pause or trailing silence",
            )
        )

    # 2. Detect sudden energy surges (potential BGM drop/climax/impact) and sudden drops.
    for idx in range(1, len(windows)):
        prev_db = windows[idx - 1]["rms_db"]
        curr_db = windows[idx]["rms_db"]
        delta = curr_db - prev_db
        if delta >= peak_delta_db and curr_db >= mean_db - 2.0:
            events.append(
                AudioPeak(
                    start_sec=windows[idx]["start_sec"],
                    end_sec=windows[idx]["end_sec"],
                    rms_db=curr_db,
                    kind="peak",
                    note=f"Sharp audio surge (+{delta:.1f} dB) — possible BGM beat drop, climax, or SFX impact",
                )
            )
        elif delta <= -peak_delta_db and prev_db >= mean_db - 2.0 and curr_db > silence_threshold_db:
            events.append(
                AudioPeak(
                    start_sec=windows[idx]["start_sec"],
                    end_sec=windows[idx]["end_sec"],
                    rms_db=curr_db,
                    kind="drop",
                    note=f"Sudden audio pullback ({delta:.1f} dB) — possible breakdown or dramatic pause",
                )
            )

    # 3. Detect active-audio windows with no subtitle dialogue (likely pure BGM/instrumental).
    if subtitle_cues is not None:
        music_start: float | None = None
        music_end = 0.0
        music_dbs: list[float] = []
        for w in windows:
            is_active = w["rms_db"] > silence_threshold_db + 4.0
            has_speech = any(
                c.end_sec > w["start_sec"] and c.start_sec < w["end_sec"] for c in subtitle_cues
            )
            if is_active and not has_speech:
                if music_start is None:
                    music_start = w["start_sec"]
                music_end = w["end_sec"]
                music_dbs.append(w["rms_db"])
            else:
                if music_start is not None and (music_end - music_start) >= 3.0:
                    events.append(
                        AudioPeak(
                            start_sec=music_start,
                            end_sec=music_end,
                            rms_db=round(sum(music_dbs) / len(music_dbs), 1),
                            kind="music_or_nonvocal",
                            note="Sustained audio with no dialogue cues — likely pure BGM or ambient SFX",
                        )
                    )
                music_start = None
                music_dbs = []
        if music_start is not None and (music_end - music_start) >= 3.0:
            events.append(
                AudioPeak(
                    start_sec=music_start,
                    end_sec=music_end,
                    rms_db=round(sum(music_dbs) / len(music_dbs), 1),
                    kind="music_or_nonvocal",
                    note="Sustained audio with no dialogue cues — likely pure BGM or ambient SFX",
                )
            )

    events.sort(key=lambda e: (e.start_sec, e.kind))

    peak_count = sum(1 for e in events if e.kind == "peak")
    music_spans = [e for e in events if e.kind == "music_or_nonvocal"]
    overview_parts = [
        f"Mean active loudness {mean_db:.1f} dBFS (peak {max_db:.1f} dBFS, dynamic range {dynamic_range:.1f} dB).",
        f"Detected {peak_count} sharp energy surges.",
    ]
    if music_spans:
        span_text = ", ".join(
            f"[{format_timestamp(e.start_sec)}-{format_timestamp(e.end_sec)}]" for e in music_spans[:5]
        )
        overview_parts.append(f"Non-vocal/pure-BGM candidate intervals: {span_text}.")

    return {
        "duration_sec": windows[-1]["end_sec"],
        "mean_db": round(mean_db, 2),
        "max_db": round(max_db, 2),
        "dynamic_range_db": round(dynamic_range, 2),
        "events": events,
        "music_overview": " ".join(overview_parts),
    }

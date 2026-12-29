"""FFmpeg/ffprobe media processing and 3x3 timestamped grid sheet stitching."""

from __future__ import annotations

from .processes import run_media_command
from .tool_diagnostics import stage

import json
import math
from fractions import Fraction
import re
import subprocess
from pathlib import Path
from typing import Any, Callable

from .models import VideoMetadata, frame_timecode

CommandRunner = Callable[[list[str]], subprocess.CompletedProcess[str]]


def default_command_runner(argv: list[str]) -> subprocess.CompletedProcess[str]:
    return run_media_command(argv)


def _parse_fps(rate_str: str) -> float:
    if not rate_str or rate_str == "0/0":
        return 0.0
    if "/" in rate_str:
        num, den = rate_str.split("/", 1)
        try:
            d = float(den)
            return float(num) / d if d != 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return float(rate_str)
    except ValueError:
        return 0.0


@stage("media_probe")
def probe_video(
    video_path: Path,
    *,
    ffprobe_bin: str = "ffprobe",
    runner: CommandRunner = default_command_runner,
) -> VideoMetadata:
    """Inspect local video streams via ffprobe."""
    return probe_container(video_path, ffprobe_bin=ffprobe_bin, runner=runner)[0]


def probe_container(video_path: Path, *, ffprobe_bin: str, runner: CommandRunner) -> tuple[VideoMetadata, dict]:
    """Preserve format facts for delivery without changing serialized reports."""
    if not video_path.is_file():
        raise FileNotFoundError(f"Video file not found: {video_path}")

    cmd = [
        ffprobe_bin,
        "-v",
        "error",
        "-protocol_whitelist",
        "file,pipe",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(video_path),
    ]
    proc = runner(cmd)
    if proc.returncode != 0:
        raise RuntimeError(f"ffprobe failed (exit {proc.returncode}): {proc.stderr.strip()}")

    data = json.loads(proc.stdout or "{}")
    fmt = data.get("format", {})
    streams = data.get("streams", [])
    v_stream = next((s for s in streams if s.get("codec_type") == "video"), {})
    a_stream = next((s for s in streams if s.get("codec_type") == "audio"), None)

    duration = float(fmt.get("duration") or v_stream.get("duration") or 0.0)
    fps = _parse_fps(str(v_stream.get("avg_frame_rate") or v_stream.get("r_frame_rate") or "0"))

    return VideoMetadata(
        source=str(video_path),
        source_type="local",
        title=video_path.stem,
        duration_sec=duration,
        width=int(v_stream.get("width") or 0),
        height=int(v_stream.get("height") or 0),
        fps=round(fps, 3),
        has_audio=a_stream is not None,
        audio_codec=str(a_stream.get("codec_name", "")) if a_stream else "",
        video_codec=str(v_stream.get("codec_name", "")),
        file_size_bytes=video_path.stat().st_size,
        platform="local",
    ), fmt


def compute_sample_timestamps(start_sec: float, end_sec: float, count: int) -> list[float]:
    """Compute evenly spaced timestamps across [start_sec, end_sec]."""
    count = max(1, count)
    start_sec = max(0.0, start_sec)
    end_sec = max(start_sec, end_sec)
    if count == 1 or math.isclose(start_sec, end_sec):
        return [start_sec]
    step = (end_sec - start_sec) / (count - 1)
    return list(dict.fromkeys(start_sec + i * step for i in range(count)))


JPEG_QUALITY = 90
FRAME_BOUNDS = {"low": (640, 360), "medium": (1280, 720), "high": (1920, 1080)}


@stage("frame_extraction")
def extract_frames(
    video_path: Path,
    timestamps: list[float],
    output_dir: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    runner: CommandRunner = default_command_runner,
    image_format: str = "png",
    allow_empty: bool = False,
    max_size: tuple[int, int] | None = None,
) -> list[dict[str, Any]]:
    """Extract frames and report their decoded presentation timestamps."""
    output_dir.mkdir(parents=True, exist_ok=True)
    extracted: list[dict[str, Any]] = []
    seen = set()
    for index, ts in enumerate(dict.fromkeys(round(ts, 6) for ts in timestamps), 1):
        target = output_dir / f"frame_{index:02d}_{round(ts * 1000):07d}ms.png"
        target.unlink(missing_ok=True)
        proc = runner([
            ffmpeg_bin, "-y", "-hide_banner", "-nostats", "-loglevel", "info", "-copyts", "-start_at_zero",
            "-protocol_whitelist", "file,pipe", "-ss", f"{ts:.6f}", "-i", str(video_path), "-frames:v", "1",
            "-vf", "showinfo=checksum=0",
            "-fps_mode", "passthrough", str(target),
        ])
        if proc.returncode:
            raise RuntimeError(f"ffmpeg frame extraction failed (exit {proc.returncode}).")
        if not target.is_file() or not target.stat().st_size:
            continue
        log = proc.stderr or ""
        time_base = re.search(r"config in time_base:\s*(\d+/[1-9]\d*)", log)
        frame = re.search(r"\bn:\s*0\s+pts:\s*(-?\d+)\s+pts_time:", log)
        if not time_base or not frame:
            raise RuntimeError("FFmpeg did not report a presentation timestamp for the extracted frame.")
        actual = float(int(frame[1]) * Fraction(time_base[1]))
        if actual in seen:
            target.unlink()
            continue
        seen.add(actual)
        label = frame_timecode(actual)
        target = encode_frame(target, image_format, max_size)
        extracted.append({"timestamp_sec": actual, "timestamp": label, "path": str(target), **image_metadata(target)})
    if timestamps and not extracted and not allow_empty:
        raise RuntimeError("ffmpeg produced zero valid frames for requested timestamps.")
    return extracted


def encode_frame(path: Path, image_format: str, max_size: tuple[int, int] | None) -> Path:
    """Encode a decoded PNG frame for its delivery format and size."""
    if max_size is None and image_format == "png":
        return path

    from PIL import Image

    with Image.open(path) as encoded:
        image = encoded.convert("RGB")
    if max_size:
        image.thumbnail(max_size, Image.Resampling.LANCZOS)
    if image_format == "jpeg":
        jpeg = path.with_suffix(".jpg")
        image.save(jpeg, quality=JPEG_QUALITY)
        path.unlink()
        return jpeg
    image.save(path)
    return path


def image_metadata(path: Path) -> dict[str, int | str]:
    """Read the dimensions and MIME type from the encoded image."""
    from PIL import Image

    with Image.open(path) as image:
        return {"width": image.width, "height": image.height, "mime_type": Image.MIME[image.format]}


@stage("media_processing")
def extract_audio_wav(
    video_path: Path,
    output_wav: Path,
    *,
    ffmpeg_bin: str = "ffmpeg",
    sample_rate: int = 16000,
    runner: CommandRunner = default_command_runner,
) -> Path:
    """Extract mono 16-bit PCM WAV audio track for loudness/BGM peak analysis or ASR."""
    output_wav.parent.mkdir(parents=True, exist_ok=True)
    cmd = [
        ffmpeg_bin,
        "-y",
        "-protocol_whitelist", "file,pipe",
        "-i",
        str(video_path),
        "-vn",
        "-ac",
        "1",
        "-ar",
        str(sample_rate),
        "-c:a",
        "pcm_s16le",
        str(output_wav),
    ]
    proc = runner(cmd)
    if proc.returncode != 0:
        raise RuntimeError(f"ffmpeg audio extraction failed: {proc.stderr.strip()}")
    return output_wav


def stitch_grid_sheet(
    frame_entries: list[dict[str, Any]],
    output_path: Path,
    *,
    cols: int = 3,
    tile_width: int = 480,
    tile_height: int = 270,
) -> Path:
    """Stitch timestamped frames into a contact sheet."""
    from PIL import Image, ImageDraw
    if not frame_entries:
        raise ValueError("Cannot stitch an empty frame list")

    output_path.parent.mkdir(parents=True, exist_ok=True)
    cols = max(1, min(cols, len(frame_entries)))
    rows = math.ceil(len(frame_entries) / cols)

    canvas = Image.new("RGB", (cols * tile_width, rows * tile_height), color=(18, 18, 22))
    draw = ImageDraw.Draw(canvas)

    for idx, entry in enumerate(frame_entries):
        r, c = divmod(idx, cols)
        x0, y0 = c * tile_width, r * tile_height
        with Image.open(entry["path"]) as im:
            im_rgb = im if im.mode == "RGB" else im.convert("RGB")
            im_rgb.thumbnail((tile_width, tile_height))
            dx = x0 + (tile_width - im_rgb.width) // 2
            dy = y0 + (tile_height - im_rgb.height) // 2
            canvas.paste(im_rgb, (dx, dy))

        label = f"#{idx + 1} {entry.get('timestamp', '')}".strip()
        draw.rectangle([x0 + 6, y0 + 6, x0 + 6 + len(label) * 7 + 12, y0 + 26], fill=(0, 0, 0))
        draw.text((x0 + 12, y0 + 10), label, fill=(255, 255, 255))

    if output_path.suffix.lower() in {".jpg", ".jpeg"}:
        canvas.save(output_path, quality=JPEG_QUALITY)
    else:
        canvas.save(output_path)
    return output_path

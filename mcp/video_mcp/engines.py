"""Dual-engine video comprehension router: Gemini Native Audio+Visual Proxy & Local Fallback."""

from __future__ import annotations

from decimal import Decimal
import math
import json
import re
from pathlib import Path
from typing import Any, Callable

from .audio import analyze_wav_envelope
from .cache import is_url
from .config import (
    Settings,
    normalize_default_engine,
    normalize_thinking_level,
)
from .gemini_files import wait_for_file
from .media import (
    CommandRunner,
    default_command_runner,
    extract_audio_wav,
    probe_video,
)
from .models import (
    AudioPeak,
    TimelineSegment,
    VideoAnalysisReport,
    VideoMetadata,
)
from .subtitles import (
    SubtitleCue,
    filter_asr_hallucinations,
    find_sidecar_subtitles,
    load_subtitle_file,
    slice_cues,
)
from .timeline import native_chapters
from .tool_diagnostics import DeliveryError, OperationInProgress
from .url_fetcher import (
    MissingAudioTrack, download_video, detect_platform, fetch_url_metadata_and_subtitles,
)

STRUCTURED_PROMPT_TEMPLATE = """You are an expert multimodal video analyst watching this video with synchronized picture AND native audio (dialogue, sound effects, and background music).

Analyzed clip scope: {clip_scope}
User focus: {focus}

Return ONLY valid JSON (no markdown fences) matching this exact schema:
{{
  "summary": "Concise 2-4 sentence holistic summary clearly grounded in observed audiovisual facts.",
  "music_overview": "Observed BGM style/genre, instruments, tempo/BPM impression, volume/mood shifts, or '[no BGM observed]' if absent.",
  "segments": [
    {{
      "start_sec": {sample_start},
      "end_sec": {sample_end},
      "visual": "DIRECT OBSERVATIONS ONLY: visible actions, camera moves, literal on-screen text/UI, objects, expressions. Mark unreadable text as '[unreadable]'.",
      "dialogue": "DIRECT OBSERVATIONS ONLY: verbatim key spoken lines or lyrics (or '[non-vocal]' if none).",
      "bgm_and_audio": "DIRECT OBSERVATIONS ONLY: audible music instruments/genre, tempo/volume shifts, concrete sound effects.",
      "sync_notes": "INFERRED AUDIO-VISUAL SYNC: how edits, cuts, or actions align with music beats or audio cues (or empty string if none).",
      "inference_notes": "INFERRED INTERPRETATION ONLY: speaker intent, emotional subtext, editing purpose, or uncertain hypotheses separated from raw facts.",
      "tags": ["intro", "beat-drop"]
    }}
  ]
}}

Rules:
- Strictly separate DIRECT OBSERVATIONS (`visual`, `dialogue`, `bgm_and_audio`) from INFERENCES (`sync_notes`, `inference_notes`). Never state uncertain guesses or unreadable small text as observed facts.
- Cover the entire analyzed scope chronologically without skipping middle sections.
- Pay special attention to background music changes, beat drops, cut-on-beat sync points, and non-vocal musical sections.
- {time_rule}
"""


MEDIA_RESOLUTION_TILES: dict[str, tuple[int, int]] = {
    "low": (320, 180),
    "medium": (480, 270),
    "high": (720, 405),
}

def normalize_video_fps(raw_fps: float | int | None) -> float:
    value = float(raw_fps) if raw_fps is not None else 0.0
    if not math.isfinite(value) or value < 0:
        raise ValueError("video_fps must be finite and non-negative (0 uses the model default).")
    return value


def _format_proto_duration(seconds: float) -> str:
    """Format seconds as a protobuf Duration string accepted by Gemini VideoMetadata (e.g. '65s' or '12.5s')."""
    value = Decimal(str(seconds))
    if not value.is_finite() or value < 0 or value.normalize().as_tuple().exponent < -9:
        raise ValueError("Video offset requires nonnegative seconds with at most 9 fractional digits.")
    return format(value.normalize(), "f") + "s"


def video_offsets(start_sec, end_sec):
    offsets = {key: _format_proto_duration(value) for key, value in
               (("start_offset", start_sec), ("end_offset", end_sec)) if value is not None}
    if end_sec is not None and Decimal(offsets["end_offset"][:-1]) <= Decimal(offsets.get("start_offset", "0s")[:-1]):
        raise ValueError("Serialized video end_time must exceed start_time. Use frame zoom for a point.")
    return offsets


def _build_gemini_video_metadata(
    types_mod: Any,
    *,
    video_fps: float = 0.0,
    start_sec: float | None = None,
    end_sec: float | None = None,
) -> Any | None:
    """Build google.genai.types.VideoMetadata(fps=..., start_offset=..., end_offset=...) when needed."""
    offsets = video_offsets(start_sec, end_sec)
    vm_kwargs = dict(offsets)
    if video_fps > 0:
        vm_kwargs["fps"] = float(video_fps)
    if not vm_kwargs:
        return None
    metadata = types_mod.VideoMetadata(**vm_kwargs)
    if offsets and hasattr(metadata, "model_dump"):
        sent = metadata.model_dump(mode="json", by_alias=True, exclude_none=True)
        if any(sent.get(alias) != offsets.get(key) for alias, key in
               (("startOffset", "start_offset"), ("endOffset", "end_offset"))):
            raise ValueError("SDK serialization changed video offsets. Refusing to send this interval.")
    return metadata


def choose_engine(
    requested: str,
    settings: Settings,
    *,
    default_engine_override: str | None = None,
    gemini_configured: bool = False,
) -> tuple[str, list[str]]:
    """Resolve requested engine ('default' | 'auto' | 'gemini' | 'local')."""
    req = (requested or "").strip().lower()
    if not req or req == "default":
        base_default = default_engine_override if default_engine_override is not None else settings.default_engine
        req = normalize_default_engine(base_default, default="auto")
    warnings: list[str] = []
    if req == "local":
        return "local", warnings
    if req == "gemini":
        if not gemini_configured:
            raise RuntimeError(
                "Engine 'gemini' requires an enabled API Profile."
            )
        return "gemini", warnings
    if req == "auto":
        if gemini_configured:
            return "gemini", warnings
        warnings.append(
            "No Gemini API Profile is enabled; automatically routed to 'local' engine "
            "(subtitles and WAV energy analysis)."
        )
        return "local", warnings
    raise ValueError(f"Unsupported engine={requested!r}. Choose 'default', 'auto', 'gemini', or 'local'.")


def _extract_json_object(raw_text: str) -> dict[str, Any]:
    text = raw_text.strip()
    decoder = json.JSONDecoder()
    for candidate in (text, *re.findall(r"^\s*```(?:json)?[ \t]*\r?\n(.*?)^\s*```[ \t]*$", text,
                                        flags=re.IGNORECASE | re.MULTILINE | re.DOTALL)):
        try:
            value = json.loads(candidate)
        except ValueError:
            start = candidate.find("{")
            if start < 0:
                continue
            try:
                value, _ = decoder.raw_decode(candidate[start:])
            except ValueError:
                continue
        if isinstance(value, dict):
            return value
    raise ValueError("Gemini response contains no JSON report object.")


def _build_gemini_generation_config(
    types_mod: Any,
    media_resolution: str,
    *,
    thinking_level: str = "auto",
) -> Any | None:
    """Build GenerateContentConfig with media_resolution and optional thinking_level."""
    config = {"media_resolution": f"MEDIA_RESOLUTION_{media_resolution.upper()}"}
    if thinking_level != "auto":
        config["thinking_config"] = types_mod.ThinkingConfig(thinking_level=thinking_level.upper())
    return types_mod.GenerateContentConfig(**config)


def _default_gemini_caller(
    _credential: str,
    model_name: str,
    local_video: Path | None,
    youtube_url: str | None,
    prompt: str,
    *,
    media_resolution: str = "medium",
    thinking_level: str = "auto",
    video_fps: float = 0.0,
    start_sec: float | None = None,
    end_sec: float | None = None,
    request_receipts: list[dict] | None = None,
    profile,
    profile_policy=None,
    usage=None,
) -> str:
    """Call Google GenAI SDK (Developer API) with native video+audio & thinking_level."""
    try:
        from google.genai import types  # type: ignore
    except ImportError as exc:
        raise RuntimeError(
            "google-genai SDK is not installed. Run `pip install google-genai` "
            "or switch to engine='local'."
        ) from exc

    from .gemini_diagnostics import GeminiDiagnostics
    from .gemini_usage import generate
    from .gemini_profiles import client_for
    diagnostics = GeminiDiagnostics(model_name, profile, usage)
    with diagnostics.stage("client_init"):
        client = client_for(profile)
    uploaded = None
    try:
        video_meta = _build_gemini_video_metadata(
            types, video_fps=video_fps, start_sec=start_sec, end_sec=end_sec
        )
        if youtube_url is not None:
            contents: list[Any] = [types.Part(
                file_data=types.FileData(file_uri=youtube_url, mime_type="video/mp4"),
                video_metadata=video_meta,
            ), prompt]
        elif local_video is not None:
            if usage:
                usage.authorize(profile.name, model_name, profile_policy)
            with diagnostics.stage("files_upload"):
                uploaded = client.files.upload(file=str(local_video))
            with diagnostics.stage("files_poll"):
                uploaded = wait_for_file(client, uploaded)
            contents = [types.Part(file_data=types.FileData(file_uri=uploaded.uri, mime_type=uploaded.mime_type),
                                   video_metadata=video_meta), prompt]
        else:
            raise ValueError("Either local_video or youtube_url must be provided.")

        gen_config = _build_gemini_generation_config(
            types, media_resolution, thinking_level=thinking_level
        )
        part_metadata = getattr(contents[0], "video_metadata", None)
        part_fps = getattr(part_metadata, "fps", None)
        api_resolution = getattr(gen_config, "media_resolution", None)
        api_thinking = getattr(getattr(gen_config, "thinking_config", None), "thinking_level", None)
        response, receipt = generate(client, model_name, contents, gen_config,
                                     profile=profile,
                                     policy=profile_policy, usage=usage)
        if request_receipts is not None:
            request_receipts.append({
                **receipt,
                "model_version": getattr(response, "model_version", None),
                "fps": part_fps, "resolution": str(api_resolution).split(".")[-1],
                "thinking_level": str(api_thinking).split(".")[-1] if api_thinking else None,
                "offsets": [getattr(part_metadata, "start_offset", None), getattr(part_metadata, "end_offset", None)],
            })
        return getattr(response, "text", "") or ""
    finally:
        if uploaded is not None:
            with diagnostics.stage("files_delete", cleanup=True):
                client.files.delete(name=uploaded.name)
        with diagnostics.stage("client_close", cleanup=True):
            close = getattr(client, "close", None)
            if close is not None:
                close()


def _apply_probe(metadata: VideoMetadata, probed: VideoMetadata, *, require_duration=False):
    """Merge URL information with the measured properties of the selected copy."""
    if require_duration or metadata.duration_sec <= 0:
        metadata.duration_sec = probed.duration_sec
    if metadata.width <= 0:
        metadata.width = probed.width
    if metadata.height <= 0:
        metadata.height = probed.height
    if metadata.fps <= 0 and probed.fps > 0:
        metadata.fps = probed.fps
    metadata.audio_codec = probed.audio_codec
    if not metadata.video_codec:
        metadata.video_codec = probed.video_codec
    if metadata.file_size_bytes <= 0 and probed.file_size_bytes > 0:
        metadata.file_size_bytes = probed.file_size_bytes
    metadata.has_audio = probed.has_audio
    return probed.duration_sec


class GeminiNativeEngine:
    """Native full audio+video comprehension proxy (visuals + dialogue + BGM + sync)."""

    def __init__(
        self,
        settings: Settings,
        *,
        runner: CommandRunner = default_command_runner,
        gemini_caller: Callable[..., str] | None = None,
    ) -> None:
        self.settings = settings
        self.runner = runner
        self.gemini_caller = gemini_caller or _default_gemini_caller

    def prepare_url(self, source, target):
        warnings = []
        try:
            metadata = fetch_url_metadata_and_subtitles(
                source, None, private=self.settings.public_bv_cache,
                ytdlp_bin=self.settings.ytdlp_bin,
                cookies_from_browser=self.settings.ytdlp_cookies_from_browser, runner=self.runner,
            ).metadata
        except Exception as exc:
            warnings.append(f"Tier-1 metadata probe skipped ({type(exc).__name__}).")
            metadata = VideoMetadata(source=source, source_type="url", title=source, platform=detect_platform(source))
        video = download_video(self.settings, source, target, self.runner, purpose="analysis",
                               source_codec=metadata.audio_codec)
        _apply_probe(metadata, video.metadata, require_duration=True)
        return video, metadata, warnings

    def analyze(
        self,
        source: str,
        *,
        cache_key: str,
        work_dir: Path,
        focus: str = "",
        media_resolution: str = "medium",
        thinking_level: str = "auto",
        model: str,
        video_fps: float = 0.0,
        start_sec: float | None = None,
        end_sec: float | None = None,
        request_receipts: list[dict] | None = None,
        profile,
        profile_policy=None,
        usage=None,
        clip_timecodes: bool = False,
        prepared=None,
    ) -> VideoAnalysisReport:
        warnings: list[str] = []
        local_video: Path | None = None
        youtube_url: str | None = None
        duration = None
        metadata: VideoMetadata

        if prepared:
            video, metadata, warnings = prepared
            local_video = video.path
            duration = metadata.duration_sec
        elif is_url(source):
            youtube_url = source
            metadata = VideoMetadata(source=source, source_type="url", title=source, has_audio=True, platform="youtube")
        else:
            local_video = Path(source).expanduser().resolve()
            if not local_video.is_file():
                raise FileNotFoundError(f"Local video file does not exist: {local_video}")
            try:
                metadata = probe_video(local_video, ffprobe_bin=self.settings.ffprobe_bin, runner=self.runner)
                duration = metadata.duration_sec
            except Exception:
                warnings.append("ffprobe metadata unavailable; proceeding with direct Gemini upload.")
                metadata = VideoMetadata(
                    source=str(local_video),
                    source_type="local",
                    title=local_video.stem,
                    has_audio=True,
                    file_size_bytes=local_video.stat().st_size,
                    platform="local",
                )

        # Only the probed duration bounds the submitted clip or the timeline.
        metadata.duration_sec = duration if duration and math.isfinite(duration) and duration > 0 else 0.0
        eff_start_sec = start_sec
        eff_end_sec = end_sec
        if metadata.duration_sec > 0 and (eff_start_sec is not None or eff_end_sec is not None):
            if eff_start_sec is not None and eff_start_sec >= metadata.duration_sec:
                raise ValueError(
                    f"Requested start_time ({eff_start_sec:g}s) is outside video duration ({metadata.duration_sec:g}s)."
                )
            if eff_end_sec is not None and eff_end_sec > metadata.duration_sec:
                warnings.append(
                    f"Requested end_time ({eff_end_sec:g}s) exceeded video duration ({metadata.duration_sec:g}s); clamped to end."
                )
                eff_end_sec = metadata.duration_sec

        clip_window = ""
        if eff_start_sec is not None or eff_end_sec is not None:
            offsets = video_offsets(eff_start_sec, eff_end_sec)
            s_lbl = offsets.get("start_offset", "0s")
            e_lbl = offsets.get("end_offset", "end")
            clip_window = f"{s_lbl}-{e_lbl}"
            clip_scope = f"Focused time window [{s_lbl} to {e_lbl}] (report timestamps in absolute video seconds)"
        else:
            clip_scope = "Full video from start to end"

        prompt = STRUCTURED_PROMPT_TEMPLATE.format(
            clip_scope=clip_scope,
            sample_start='"00:00"' if clip_timecodes else "0.0",
            sample_end='"00:12.500"' if clip_timecodes else "12.5",
            time_rule=(
                'Return start_sec and end_sec as MM:SS strings, with .sss for fractional timestamps. '
                'Never output numeric timestamps or omit the colon. The supplied video is a standalone physical clip. '
                'Its first frame is 00:00. Report every timestamp relative to the start of this submitted clip.'
                if clip_timecodes else
                "Use numeric seconds (absolute timeline seconds when a clip range is specified) for start_sec and end_sec."
            ),
            focus=focus.strip() or "Full narrative, on-screen actions, dialogue, and background music evolution",
        )
        effective_thinking = normalize_thinking_level(
            thinking_level, default=self.settings.thinking_level
        )
        from .gemini_diagnostics import redact_error
        from .gemini_profiles import ProfileError

        if profile.name == "paid" and usage is None:
            raise ProfileError("Paid budget unverified: missing ledger.")
        # Avoid SDK setup for an already blocked Paid request. A competing request
        # can become pending during setup, before the default caller uploads.
        if usage and (profile.name == "paid" or self.gemini_caller is not _default_gemini_caller):
            usage.authorize(profile.name, model, profile_policy)
        try:
            raw_text = self.gemini_caller(
                profile.key, model, local_video, youtube_url, prompt,
                media_resolution=media_resolution, thinking_level=effective_thinking,
                video_fps=video_fps, start_sec=eff_start_sec, end_sec=eff_end_sec,
                request_receipts=request_receipts, profile=profile, profile_policy=profile_policy, usage=usage,
            )
        except (ProfileError, DeliveryError, OperationInProgress):
            raise
        except Exception as exc:
            code = getattr(exc, "code", None)
            status = f"HTTP {code}: " if isinstance(code, int) else ""
            raise ProfileError(status + (redact_error(str(exc), profile.key) or type(exc).__name__)) from exc

        issues = []
        summary = music_overview = ""
        items = None
        try:
            parsed = _extract_json_object(raw_text)
            summary = str(parsed.get("summary") or "").strip()
            music_overview = str(parsed.get("music_overview") or "").strip()
            items = parsed.get("segments")
            if items is not None and not isinstance(items, list):
                issues.append("INVALID_ROW")
                items = None
        except (ValueError, TypeError, AttributeError, OverflowError):
            issues.append("MALFORMED_MODEL_REPORT")
            warnings.append("The original model response is retained in the local report.")

        segments, capture = native_chapters(items or [], metadata.duration_sec, eff_start_sec, eff_end_sec,
                                            issues=issues, clip=clip_timecodes)
        return VideoAnalysisReport(
            cache_key=cache_key,
            source=source,
            engine_used=f"gemini:{model}",
            detail=None,
            summary=summary,
            music_overview=music_overview,
            metadata=metadata,
            segments=segments,
            warnings=warnings,
            raw_model_output=raw_text,
            analysis_capture=capture,
            media_resolution=media_resolution,
            video_fps=video_fps if video_fps > 0 else 1.0,
            clip_window=clip_window,
            capability_scope="gemini:native_audiovisual_perception_with_fact_inference_separation",
        )


class LocalFallbackEngine:
    """Offline/private fallback with subtitles and a WAV loudness envelope."""

    def __init__(
        self,
        settings: Settings,
        *,
        runner: CommandRunner = default_command_runner,
    ) -> None:
        self.settings = settings
        self.runner = runner

    def analyze(
        self,
        source: str,
        *,
        cache_key: str,
        work_dir: Path,
        detail: str = "balanced",
        focus: str = "",
        media_resolution: str = "medium",
        start_sec: float | None = None,
        end_sec: float | None = None,
        target=None,
    ) -> VideoAnalysisReport:
        work_dir.mkdir(parents=True, exist_ok=True)
        warnings: list[str] = []
        partial = False
        raw_cues: list[SubtitleCue] = []
        binding = ""
        local_video: Path | None = None

        if is_url(source):
            fetched = fetch_url_metadata_and_subtitles(
                source,
                work_dir,
                private=self.settings.public_bv_cache,
                ytdlp_bin=self.settings.ytdlp_bin,
                cookies_from_browser=self.settings.ytdlp_cookies_from_browser,
                runner=self.runner,
            )
            metadata = fetched.metadata
            raw_cues = fetched.subtitle_cues
            warnings.extend(fetched.warnings)
            if detail == "low" and raw_cues:
                identity, _ = target.report_binding(metadata.audio_codec)
                binding = identity or ""
            else:
                try:
                    video = download_video(self.settings, source, target, self.runner, purpose="analysis",
                                           source_codec=metadata.audio_codec)
                    local_video, binding = video.path, video.identity
                    _apply_probe(metadata, video.metadata)
                except OperationInProgress:
                    raise
                except MissingAudioTrack as exc:
                    partial = True
                    warnings.append(str(exc))
                except Exception as exc:
                    partial = True
                    warnings.append(f"Skipped Tier-2 video download ({type(exc).__name__}). Returning a subtitle/metadata outline.")
        else:
            local_path = Path(source).expanduser().resolve()
            if not local_path.is_file():
                raise FileNotFoundError(f"Local video file does not exist: {local_path}")
            try:
                metadata = probe_video(local_path, ffprobe_bin=self.settings.ffprobe_bin, runner=self.runner)
                local_video = local_path
            except Exception as exc:
                # Low detail also supports a cached metadata/sidecar-only local report.
                partial = detail != "low"
                warnings.append(f"ffprobe failed ({exc}). Audio could not be confirmed.")
                metadata = VideoMetadata(
                    source=str(local_path),
                    source_type="local",
                    title=local_path.stem,
                    file_size_bytes=local_path.stat().st_size,
                    platform="local",
                )
            uploads_root = (self.settings.cache_dir / "uploads").resolve(strict=False)
            if local_path.is_relative_to(uploads_root):
                allowed_sidecar_dirs = (local_path.parent,)
            else:
                allowed_sidecar_dirs = self.settings.allowed_media_dirs
            sidecars = find_sidecar_subtitles(local_path, allowed_dirs=allowed_sidecar_dirs)
            if sidecars:
                raw_cues = load_subtitle_file(sidecars[0])
            else:
                warnings.append("No sidecar subtitle (.srt/.vtt/.json) found alongside local video.")

        cues, hallucination_gaps = filter_asr_hallucinations(raw_cues)
        if hallucination_gaps:
            warnings.append(
                f"Filtered {len(hallucination_gaps)} likely ASR hallucination/music-filler cue(s)."
            )

        audio_events: list[AudioPeak] = []
        audio_state = "no_audio" if local_video is not None and not metadata.has_audio else "not_analyzed"
        music_overview = "No audio track." if audio_state == "no_audio" else "Audio was not analyzed."
        if local_video is not None and metadata.has_audio:
            wav_path = work_dir / "audio_16k.wav"
            try:
                extract_audio_wav(local_video, wav_path, ffmpeg_bin=self.settings.ffmpeg_bin, runner=self.runner)
                if wav_path.is_file():
                    env_result = analyze_wav_envelope(wav_path, subtitle_cues=cues)
                    audio_state = "analyzed"
                    audio_events = env_result["events"]
                    music_overview = (
                        env_result["music_overview"]
                        + " (Note: local WAV loudness envelope only — does not classify music genre/mood or separate music from dialogue semantically; use engine='gemini' for semantic audio understanding.)"
                    )
                    if metadata.duration_sec <= 0:
                        metadata.duration_sec = env_result["duration_sec"]
                else:
                    partial = True
                    warnings.append("Audio extraction returned no file.")
            except Exception as exc:
                partial = True
                warnings.append(f"Audio envelope analysis skipped ({type(exc).__name__}).")
            finally:
                wav_path.unlink(missing_ok=True)

        duration = metadata.duration_sec or (max((c.end_sec for c in cues), default=0.0))
        req_start = max(0.0, start_sec) if start_sec is not None else 0.0
        req_end = max(0.0, end_sec) if end_sec is not None else None
        if req_end is not None and req_end < req_start:
            req_start, req_end = req_end, req_start

        if duration > 0 and start_sec is not None and req_start >= duration:
            raise ValueError(
                f"Requested start_time ({req_start:g}s) is outside video duration ({duration:g}s)."
            )

        win_start = req_start
        if req_end is None:
            win_end = duration
        elif duration > 0 and req_end > duration:
            warnings.append(
                f"Requested end_time ({req_end:g}s) exceeded video duration ({duration:g}s); clamped to {duration:g}s."
            )
            win_end = duration
        else:
            win_end = req_end

        clip_window = ""
        if start_sec is not None or end_sec is not None:
            s_lbl = f"{win_start:g}s"
            e_lbl = f"{win_end:g}s" if win_end > 0 else "end"
            clip_window = f"{s_lbl}-{e_lbl}"
            cues = slice_cues(cues, win_start, win_end) if win_end > 0 else cues
            audio_events = [
                e for e in audio_events if e.end_sec >= win_start and (win_end <= 0 or e.start_sec <= win_end)
            ]

        bucket_sec = 30.0 if detail == "balanced" else (15.0 if detail == "high" else 60.0)
        segments: list[TimelineSegment] = []

        if win_end > win_start:
            t = win_start
            while t < win_end:
                end_t = min(win_end, t + bucket_sec)
                bucket_cues = slice_cues(cues, t, end_t)
                dialogue_text = " ".join(c.text for c in bucket_cues).strip()
                bucket_audio = [e for e in audio_events if e.end_sec >= t and e.start_sec <= end_t]
                audio_note = "; ".join(f"{e.kind} ({e.rms_db:.1f} dBFS)" for e in bucket_audio)
                tags = sorted({e.kind for e in bucket_audio})
                segments.append(
                    TimelineSegment(
                        start_sec=round(t, 2),
                        end_sec=round(end_t, 2),
                        visual="Call zoom_in_frames(source, start_time, end_time) to view frames from this window.",
                        dialogue=dialogue_text or "[no subtitle/dialogue in this window]",
                        bgm_and_audio=audio_note or ("No sharp WAV loudness events flagged." if audio_state == "analyzed" else music_overview),
                        tags=tags,
                    )
                )
                t = end_t

        summary_bits = [
            f"Local offline analysis for '{metadata.title or source}' ({metadata.duration_sec:.1f}s).",
            f"Extracted {len(cues)} cleaned subtitle cues.",
            f"Detected {len(audio_events)} WAV acoustic energy events." if audio_state == "analyzed" else music_overview,
        ]
        if clip_window:
            summary_bits.append(f"Window: {clip_window}.")
        if focus.strip():
            summary_bits.append(f"Requested focus: {focus.strip()}.")

        return VideoAnalysisReport(
            cache_key=cache_key,
            source=source,
            engine_used="local:ffmpeg+envelope",
            detail=detail,
            summary=" ".join(summary_bits),
            music_overview=music_overview,
            metadata=metadata,
            segments=segments,
            audio_events=audio_events,
            warnings=warnings,
            media_resolution=media_resolution,
            clip_window=clip_window,
            capability_scope="local:deterministic_subtitles_and_acoustic_energy_only",
            analysis_capture={"audio_analysis": audio_state, "partial": partial,
                              **({"url_binding": binding} if target else {})},
        )

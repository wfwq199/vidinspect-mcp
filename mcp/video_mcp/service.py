"""High-level read-only MCP service layer orchestrating cache, engines, uploads, runtime prefs, and frame zoom-in."""

from __future__ import annotations

import base64
import json
import math
import re
from dataclasses import replace
from functools import partial
from time import monotonic
from pathlib import Path
from typing import Any, Callable

from . import __version__, media as media_tools
from .adaptive import Segment, analyze_adaptively, segment_plan, zoom_sample_timestamps
from .adaptive import empty_response_error, usable_report
from .analysis_tasks import AnalysisTasks
from .analysis_preferences import resolve_analysis, runtime_preferences, update_preferences
from .cache import (
    AnalysisCache,
    CACHE_SCHEMA_VERSION,
    operation_lock,
    build_cache_key,
    media_identity,
    media_stamp,
    is_url,
    compute_file_sha256,
    format_report_for_context,
    report_page,
)
from .config import Settings, normalize_media_resolution
from .diagnostics import collect_environment_report
from .engines import (
    MEDIA_RESOLUTION_TILES,
    GeminiNativeEngine,
    LocalFallbackEngine,
    choose_engine,
    video_offsets,
)
from .gemini_profiles import (GeminiProfiles, ModelOverrideAuthorizationRequired, PaidAuthorizationRequired,
                              ProfileError, atomic_json, model_id)
from .gemini_diagnostics import SECRET_LIKE, redact_error
from .gemini_usage import Usage, pricing_catalog
from .media import (
    CommandRunner,
    FRAME_BOUNDS,
    default_command_runner,
    encode_frame,
    extract_frames,
    image_metadata,
    probe_video,
    stitch_grid_sheet,
)
from .models import frame_timecode, parse_timestamp
from .security import (
    redact_host_paths,
    validate_outbound_redirects,
    validate_source_access,
)
from .subtitles import find_sidecar_subtitles
from .uploads import DEFAULT_TICKET_MINUTES, UploadManager, extract_upload_id, is_upload_ref
from .timeline import row_in_window, uncovered_ranges
from .tool_diagnostics import (
    OperationInProgress, WindowPlanError, ZoomCountError, identify_analysis, stage, tool_error, traced,
)
from .url_fetcher import (
    MediaQualificationError, analysis_video, bound_video, fetch_url_metadata_and_subtitles,
    media_target, observe_source_audio, download_video, detect_platform,
)
from .native_delivery import event

NATIVE_TIMESTAMP_WARNING = (
    "Model timestamps may drift in native video analysis. For precise localization, use fixed segmentation "
    "or verify a specific time window with start_time and end_time."
)


class VideoMCPService:
    """Video inspection service backing MCP tools (URLs, private uploads, and sandboxed local files)."""

    def __init__(
        self,
        settings: Settings | None = None,
        *,
        runner: CommandRunner = default_command_runner,
        gemini_caller: Callable[..., str] | None = None,
        runtime_preferences_path: Path | None = None,
    ) -> None:
        self.settings = settings or Settings.from_env()
        self.runner = runner
        self._runtime_prefs_path = runtime_preferences_path or self.settings.cache_dir / "runtime_prefs.json"
        self.cache = AnalysisCache(self.settings.cache_dir)
        self.analysis_tasks = AnalysisTasks(self.settings.cache_dir)
        self.uploads = UploadManager(
            self.settings.cache_dir,
            signing_seed=self.settings.oauth_passcode or self.settings.http_auth_token,
        )
        self.gemini_engine = GeminiNativeEngine(
            self.settings, runner=runner, gemini_caller=gemini_caller
        )
        self.local_engine = LocalFallbackEngine(self.settings, runner=runner)

    def get_runtime_preferences(self) -> dict[str, Any]:
        """Read the selected defaults for each new operation."""
        return runtime_preferences(self._runtime_prefs_path, self.settings)

    def gemini_admin(self):
        return GeminiProfiles(self.settings, self._runtime_prefs_path)

    def update_gemini_policy(self, policy):
        update_preferences(self._runtime_prefs_path, self.settings, {"gemini_profiles": policy})

    def update_runtime_preferences(
        self, *, default_engine=None, media_resolution=None, thinking_level=None,
        detail=None, video_fps=None, adaptive_sampling=None, segment_duration_sec=None,
        profile_analysis=None, reset_analysis=False,
    ) -> dict[str, Any]:
        changes = {
            "default_engine": default_engine, "media_resolution": media_resolution, "thinking_level": thinking_level,
            "detail": detail,
            "video_fps": video_fps, "adaptive_sampling": adaptive_sampling,
            "segment_duration_sec": segment_duration_sec,
            "profile_analysis": profile_analysis,
        }
        return update_preferences(self._runtime_prefs_path, self.settings, changes, reset=reset_analysis)

    @stage("source_validation")
    def _validate_source(self, source: str, *, check_redirects: bool = False, offline=False) -> tuple[str, Path | None, str]:
        if is_upload_ref(source):
            uploaded_path = self.uploads.resolve_upload_source(source)
            return "upload", uploaded_path, str(uploaded_path)
        if check_redirects and is_url(source):
            with stage("redirect_validation"):
                return "url", None, validate_outbound_redirects(source.strip())
        kind, local_path = validate_source_access(
            source,
            allow_local_files=self.settings.allow_local_files,
            allowed_media_dirs=self.settings.allowed_media_dirs,
            resolve_url_dns=not (offline or check_redirects),
        )
        if kind == "url":
            return "url", None, source.strip()
        assert local_path is not None
        return "local", local_path, str(local_path)

    def _resolve_media(self, url, target, *, use_cached, frames_only=False):
        if (use_cached or target.public) and target.cached_path(frames_only=frames_only):
            return url, target
        _, _, resolved = self._validate_source(url, check_redirects=True)
        return resolved, target if resolved == url else media_target(self.settings, resolved)

    def _source_identity(self, source, kind, local, normalized):
        digest = self.uploads.confirmed_sha256(source, local) if kind == "upload" else ""
        return media_identity(normalized, confirmed_sha256=digest)

    def _compute_sidecar_subtitle_hash(self, source_kind: str, resolved_local: Path | None) -> str:
        if resolved_local is None or source_kind not in {"local", "upload"}:
            return ""
        uploads_root = (self.settings.cache_dir / "uploads").resolve(strict=False)
        if resolved_local.is_relative_to(uploads_root):
            allowed_dirs: tuple[Path, ...] = (resolved_local.parent,)
        else:
            allowed_dirs = self.settings.allowed_media_dirs
        sidecars = find_sidecar_subtitles(resolved_local, allowed_dirs=allowed_dirs)
        if not sidecars:
            return "none"
        return compute_file_sha256(sidecars[0])[:16]

    def _safe_view(self, payload, *, for_task=False):
        """Return a presentation copy. Never edit report evidence or numeric receipt fields."""
        remote = for_task or not self.settings.expose_host_paths
        if remote:
            secrets = (self.settings.http_auth_token, self.settings.oauth_passcode, self.settings.oauth_client_cred,
                       *self.settings.gemini_keys().values())
            roots = {variant for root in (self.settings.cache_dir, *self.settings.allowed_media_dirs, Path.home())
                     for variant in (str(root), root.as_posix(), str(root).replace("\\", "\\\\"))}

            roots.update(json.dumps(root)[1:-1] for root in tuple(roots))

        def safe(value, field=""):
            if isinstance(value, dict):
                return {k: safe(v, k) for k, v in value.items()}
            if isinstance(value, list):
                return [safe(item, field) for item in value]
            if not isinstance(value, str):
                return value
            if not remote:
                return SECRET_LIKE.sub("<credential>", value)
            if field == "source" and not is_url(value) and not value.startswith(("local:", "upload:")):
                return f"local:{Path(value).name}"
            video_text = field in {"markdown", "raw_model_output", "summary", "music_overview", "visual",
                                   "dialogue", "bgm_and_audio", "sync_notes", "inference_notes", "tags", "note"}
            text = redact_error(value, secrets, video_text=video_text)
            if field in {"warnings", "title", "message", "upstream_reason"}:
                return redact_host_paths(text)
            # Preserve paths shown in the video except for server roots and user home paths.
            tail = r"""[^\s"'<>]"""
            if field == "raw_model_output" and value.lstrip().startswith(("{", "[")):
                # Stop at JSON line breaks, while allowing escaped Windows separators.
                tail = r"""(?:[^\s"'<>\\]|\\\\|\\(?![nrt]))"""
            for root in roots:
                if root and root in text:
                    text = re.sub(re.escape(root) + rf"(?:(?=[/\\]){tail}*)?", "<host-path>", text)
            return re.sub(rf"(?i)(?:[A-Z]:[/\\]+Users[/\\]+|/(?:home|Users)/){tail}+", "<host-path>", text)

        return safe(payload)

    def _partial_result(self, report, analysis):
        # This outline is the result itself. There is no saved report to page through.
        meta = report.metadata
        title = meta.title if meta.title and not is_url(meta.title) else "Video"
        lines = [f"## Partial outline — {redact_host_paths(title)}", report.music_overview]
        if meta.duration_sec:
            lines.append(f"Duration: {meta.duration_sec:g}s")
        if report.clip_window:
            lines.append(f"Window: {report.clip_window}")
        limit = min(4096, self.settings.inline_char_limit or 4096)
        size = sum(len(line) + 1 for line in lines)
        for segment in report.segments:
            if size >= limit:
                break
            line = f"{segment.time_range} {segment.dialogue}"
            lines.append(line)
            size += len(line) + 1
        result = self._safe_view({
            "result_status": "partial", "cache_hit": False, "engine_used": report.engine_used,
            "warnings": report.warnings, "audio_analysis": report.analysis_capture["audio_analysis"],
            "markdown": "\n".join(lines), "effective_analysis": analysis,
        }, for_task=True)
        result["markdown"] = result["markdown"][:limit]
        result["warnings"] = [w[:384] for w in result["warnings"][-5:]]
        return result

    def _render(self, report):
        if not self.settings.expose_host_paths:
            report = replace(report, warnings=[redact_host_paths(w) for w in report.warnings],
                             metadata=replace(report.metadata, title=redact_host_paths(report.metadata.title)))
        return format_report_for_context(report, md_path=self.cache.report_md_path(report.cache_key),
                                         inline_char_limit=self.settings.inline_char_limit,
                                         expose_host_paths=self.settings.expose_host_paths)

    def check_environment(self, *, portal_available: bool = True) -> dict[str, Any]:
        registry = self.gemini_admin()
        report = collect_environment_report(configured_profiles=registry.credentials)
        report["server_version"] = __version__
        if not self.settings.expose_host_paths:
            for dep in report.get("dependencies", []):
                if dep.get("kind") == "binary" and dep.get("available"):
                    dep["detail"] = Path(str(dep["detail"])).name

        prefs = registry.preferences
        routes = []
        try:
            active = registry.active()
            routes = active if prefs["default_engine"] != "local" else []
            effective_engine, _ = choose_engine(
                "default", self.settings, gemini_configured=bool(routes),
                default_engine_override=prefs["default_engine"],
            )
        except (RuntimeError, ValueError):
            active = []
            effective_engine = "gemini (Profile unavailable)"

        report["engines_ready"]["gemini_native"] = bool(routes) and any(
            dep["name"] == "google.genai" and dep["available"] for dep in report["dependencies"]
        )

        settings_url = f"{self.settings.public_base_url}/settings" if portal_available and self.settings.public_base_url else ""
        report["routing"] = {
            "default_engine": prefs["default_engine"],
            "effective_default_engine": effective_engine,
            "default_media_resolution": prefs["media_resolution"],
            "thinking_level": prefs["thinking_level"],
            "runtime_override_active": prefs["override_active"],
            "api_profile_candidates": [route.name for route in routes],
            "settings_url": settings_url,
            "global_analysis_defaults": prefs,
        }
        report["api_profiles"] = registry.analysis_environment(prefs, active)
        report["quota"] = {
            "source": "https://aistudio.google.com/docs/rate-limits",
            "active_limits": "https://aistudio.google.com/rate-limit",
            "scope": "per API project, model and tier; quotas do not follow the credential across projects",
            "rpm": "requests per minute", "tpm": "input tokens per minute", "rpd": "requests per day",
            "project_limits": {name: dict.fromkeys(("rpm", "tpm", "rpd", "remaining"), "unknown")
                               for name in ("free", "paid")},
        }
        try:
            catalog = pricing_catalog(registry.root)
            report["pricing"] = {**{key: catalog[key] for key in ("source", "currency", "updated", "models")},
                                 "status": "dated_snapshot_not_live", "unit": "per million tokens",
                                 "thinking": "Thinking tokens count at the output rate for these estimates."}
        except (OSError, KeyError, ValueError, TypeError):
            report["pricing"] = "unknown"
        report["security"] = {
            "allow_local_files": self.settings.allow_local_files,
            "allowed_media_dirs_count": len(self.settings.allowed_media_dirs),
            "expose_host_paths": self.settings.expose_host_paths,
            "http_auth_configured": bool(self.settings.http_auth_token),
            "oauth_configured": bool(self.settings.oauth_passcode),
            "public_base_url": self.settings.public_base_url,
            "upload_portal_enabled": portal_available,
            "upload_single_use": portal_available,
            "upload_requires_passcode": portal_available and bool(self.settings.oauth_passcode),
        }
        return report

    @traced
    def probe_video(self, source: str, *, history_only=False, history_offset=0) -> dict[str, Any]:
        """Read saved report references and optionally probe current media metadata."""
        if type(history_offset) is not int or history_offset < 0:
            raise ValueError("history_offset must be a non-negative integer.")
        kind, local, resolved = self._validate_source(source, check_redirects=not history_only, offline=history_only)
        binding = None
        if kind == "local":
            binding = [media_identity(resolved), self._compute_sidecar_subtitle_hash(kind, local)]
        history = self._safe_view(self.cache.history(
            kind, source.strip() if kind == "upload" else resolved, offset=history_offset, local_binding=binding))
        if history_only:
            return {"source_type": kind, **history}
        audio = "unknown"
        try:
            if local is not None:
                metadata = probe_video(local, ffprobe_bin=self.settings.ffprobe_bin, runner=self.runner)
                audio = metadata.has_audio
            else:
                metadata = fetch_url_metadata_and_subtitles(
                    resolved, None, ytdlp_bin=self.settings.ytdlp_bin,
                    private=self.settings.public_bv_cache,
                    cookies_from_browser=self.settings.ytdlp_cookies_from_browser, runner=self.runner,
                ).metadata
                if metadata.audio_codec:
                    audio = metadata.audio_codec != "none"
        except PermissionError:
            raise
        except (OSError, ValueError, RuntimeError):
            metadata = None
        if kind == "url" and metadata is not None:
            observe_source_audio(self.settings, resolved, metadata)
        fields = ("duration_sec", "fps", "width", "height", "video_codec", "audio_codec", "file_size_bytes")
        result = {name: getattr(metadata, name, None) or "unknown" for name in fields}
        result.update(source_type=kind, has_audio=audio,
                      basis="ffprobe" if local is not None else "yt-dlp format metadata")
        if audio is False:
            result["audio_codec"] = "none"
        if metadata is None and local is not None:
            result["file_size_bytes"] = local.stat().st_size
        return {**result, **history}

    def create_video_upload(self, *, valid_minutes: int = DEFAULT_TICKET_MINUTES) -> dict[str, Any]:
        """Statelessly mint a short-lived single-use browser upload link (zero disk writes)."""
        return self.uploads.create_upload(
            valid_minutes=valid_minutes,
            public_base_url=self.settings.public_base_url,
            requires_passcode=bool(self.settings.oauth_passcode),
        )

    def get_video_upload_status(self, upload_id: str) -> dict[str, Any]:
        """Check whether the user's local video upload has completed and get its `upload:<id>` source_ref."""
        return self.uploads.get_status(upload_id)

    @traced
    def inspect_video(self, source: str | None = None, **kwargs: Any) -> dict[str, Any]:
        """Synchronously analyze a URL, private upload or permitted local path."""
        _, execute = self.prepare_analysis(source, **kwargs)
        return execute()

    def prepare_analysis(
        self,
        source: str | None = None,
        *,
        engine: str | None = None,
        api_profile: str | None = None,
        detail: str | None = None,
        focus: str | None = None,
        force_refresh: bool = False,
        media_resolution: str | None = None,
        video_fps: float | None = None,
        start_time: str | float | int | None = None,
        end_time: str | float | int | None = None,
        adaptive_sampling: bool | None = None,
        segment_duration_sec: int | None = None,
        gemini_video_model: str | None = None,
        thinking_level: str | None = None,
        staged_segments: bool = False,
        _snapshot=None,
        _parsed=None,
        remote_only=False,
        analysis_key: str | None = None,
        segment_index: int | None = None,
        paid_authorized: bool = False,
        model_override_authorized: bool = False,
    ) -> tuple[tuple, Callable[[], dict[str, Any]]]:
        """Resolve effective inputs without accessing the source media."""
        if api_profile not in (None, "free", "paid"):
            raise ValueError("api_profile must be 'free' or 'paid'.")
        if gemini_video_model is not None:
            gemini_video_model = model_id(gemini_video_model)
        submitted = {
            key: value for key, value in {
                "engine": engine, "api_profile": api_profile, "detail": detail,
                "media_resolution": media_resolution, "video_fps": video_fps,
                "adaptive_sampling": adaptive_sampling,
                "segment_duration_sec": segment_duration_sec,
                "gemini_video_model": gemini_video_model, "thinking_level": thinking_level,
                "start_time": start_time, "end_time": end_time, "focus": focus,
            }.items() if value is not None
        }
        if analysis_key is not None or segment_index is not None:
            return self._prepare_window(analysis_key, segment_index, source, submitted, force_refresh,
                                        paid_authorized, model_override_authorized, remote_only)
        if api_profile == "paid" and paid_authorized is not True:
            raise PaidAuthorizationRequired("Paid analysis requires explicit user authorization.")
        if source is None:
            raise ValueError("source is required to start an analysis.")
        profiles = _snapshot or self.gemini_admin()
        prefs = profiles.preferences
        effective_engine = (engine or "default").strip().lower()
        if effective_engine in ("", "default"):
            effective_engine = prefs["default_engine"]
        configured = effective_engine != "local" and bool(profiles.active())
        if api_profile is not None or gemini_video_model is not None:
            if effective_engine == "local":
                raise ValueError("An API Profile or Gemini model requires the Gemini engine.")
            if not configured:
                raise ProfileError("The requested API Profile is unavailable under the Manager policy.")
        chosen, route_warnings = choose_engine(
            effective_engine, self.settings, gemini_configured=configured,
        )
        if remote_only:
            event("report_request", tool="inspect_video", engine=chosen)
        if chosen == "gemini":
            submitted.pop("detail", None)
        requested = {name: value for name, value in submitted.items()
                     if name != "focus" and value not in ("", "default")}
        focus = focus or ""
        profile = None
        if chosen == "gemini":
            analysis, profile = self._select_gemini(profiles, prefs, requested, api_profile)
        else:
            local_requested = {**requested, "adaptive_sampling": requested.get("adaptive_sampling", False)}
            with stage("input_validation"):
                analysis = resolve_analysis(prefs, local_requested, chosen)
        analysis["api_profile"] = profile.name if profile else None
        adaptive = analysis["adaptive_sampling"]
        with stage("timestamp_validation"):
            native = chosen == "gemini" and not adaptive
            start_sec, end_sec = (parse_timestamp(value, exact=native) if value is not None and str(value).strip()
                                  else None for value in (start_time, end_time))
            if native:
                video_offsets(start_sec, end_sec)
            elif start_sec is not None and end_sec is not None and end_sec < start_sec:
                start_sec, end_sec = end_sec, start_sec
        if adaptive and staged_segments and force_refresh:
            raise WindowPlanError("FORCE_REFRESH_NOT_ALLOWED", "Fixed-segmentation plans reuse saved windows.")
        # Source access and the definitive cache key (including redirect/local hash) remain in the worker.
        identity = (source.strip(), chosen, tuple(analysis.items()), focus.strip(), start_sec, end_sec,
                    adaptive and staged_segments)
        return identity, partial(
            self._inspect_source, source, submitted, requested, analysis, profiles, chosen, route_warnings, focus,
            start_sec, end_sec, staged_segments, force_refresh, paid_authorized, _parsed,
        )

    def _inspect_source(self, source, submitted, requested, analysis, profiles, chosen, route_warnings, focus,
                        start_sec, end_sec, staged_segments, force_refresh, paid_authorized, parsed, *, cache_only=False):
        if cache_only and analysis["adaptive_sampling"] and staged_segments:
            return None
        began = monotonic()
        source_kind, resolved_local, normalized_source = self._validate_source(source, offline=True)
        clip_window = ""
        if start_sec is not None or end_sec is not None:
            s_lbl = str(start_sec).removesuffix(".0") + "s" if start_sec is not None else "0s"
            e_lbl = str(end_sec).removesuffix(".0") + "s" if end_sec is not None else "end"
            clip_window = f"{s_lbl}-{e_lbl}"

        resolved_res = analysis["media_resolution"]
        active_model = analysis["gemini_video_model"]
        active_thinking = analysis["thinking_level"] if chosen == "gemini" else ""
        fps = analysis["video_fps"] or 0.0
        model_ver = active_model if chosen == "gemini" else "local:ffmpeg+envelope"
        adaptive = analysis["adaptive_sampling"]
        session_id = f"upload:{extract_upload_id(source)}" if source_kind == "upload" else ""
        cache_inputs = dict(
            source=normalized_source,
            engine=chosen,
            model_version=model_ver,
            thinking_level=active_thinking,
            detail=analysis.get("detail"),
            focus=focus,
            media_resolution=resolved_res,
            video_fps=fps,
            clip_window=clip_window,
            session_id=session_id,
            api_profile=analysis["api_profile"] or "",
            segment_duration_sec=analysis["segment_duration_sec"] if adaptive else None,
        )
        # Only selection is frozen. A queued job may start under a different policy.
        if chosen == "gemini":
            with stage("model_selection"):
                profiles.current_policy(analysis["api_profile"], active_model)
        direct = target = None
        if source_kind == "url":
            target = media_target(self.settings, normalized_source, parsed)
            cache_inputs["session_id"] = target.scope
            if not force_refresh and not (adaptive and staged_segments):
                with stage("cache_lookup"):
                    direct = self._current_report(cache_inputs, target)
            if cache_only and direct is None:
                return None
            if direct is None:
                original = normalized_source
                normalized_source, target = self._resolve_media(original, target, use_cached=adaptive)
                cache_inputs.update(source=normalized_source, session_id=target.scope)
                if normalized_source != original and not (force_refresh or adaptive and staged_segments):
                    direct = self._current_report(cache_inputs, target)
        with stage("cache_identity"):
            cache_inputs["subtitle_hash"] = self._compute_sidecar_subtitle_hash(source_kind, resolved_local)
            identity = self._source_identity(source, source_kind, resolved_local, normalized_source)
            metadata = None
            binding = {}
            if adaptive and staged_segments and source_kind == "url":
                video = download_video(self.settings, normalized_source, target, self.runner, purpose="analysis")
                metadata = video.metadata
                binding = {"media_stamp": video.stamp, "content_identity": video.identity, "media_scope": target.scope}
                if video.path.parent != target.directory:
                    binding["media_store"] = video.path.parent.name
                # Use v4's session dimension for the actual copy behind the URL.
                cache_inputs["session_id"] = target.scope + video.identity
            cache_key = build_cache_key(**cache_inputs, confirmed_identity=identity)

        if adaptive and staged_segments:
            snapshot = {
                "source": source, "requested_analysis": submitted, "effective_analysis": analysis,
                "cache_inputs": cache_inputs, "paid_authorized": paid_authorized,
                "media_identity": identity, **binding,
            }
            return self._prepare_segments(cache_key, normalized_source, snapshot, start_sec, end_sec, metadata)

        return self._execute_analysis(
            cache_key, source, source_kind, resolved_local, normalized_source,
            cache_inputs, requested, analysis, profiles, route_warnings,
            start_sec, end_sec, began, force_refresh=force_refresh, paid_authorized=paid_authorized, direct=direct, cache_only=cache_only,
            local_identity=identity, target=target,
        )

    def _prepare_window(self, analysis_key, index, source, requested, force_refresh,
                        paid_authorized, model_override_authorized, remote_only):
        if type(index) is not int or index < 1:
            raise WindowPlanError("SEGMENT_INDEX_INVALID", "segment_index must be an integer starting at 1.")
        if requested.get("adaptive_sampling") is False or requested.get("engine") == "local":
            raise WindowPlanError("ANALYSIS_MODE_MISMATCH", "A planned window requires fixed Gemini segmentation.")
        if not analysis_key:
            raise WindowPlanError("PLAN_NOT_FOUND", "Provide an analysis_key returned by inspect_video.")
        try:
            plan = self._load_segment_plan(analysis_key)
        except ValueError:
            raise WindowPlanError("PLAN_NOT_FOUND", "No fixed-segmentation plan exists for this key.") from None
        if plan is None:
            raise WindowPlanError("PLAN_NOT_FOUND", "No fixed-segmentation plan exists for this key.")
        if remote_only and not is_url(plan["source"]):
            raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "This endpoint accepts only URL plans.")
        if index > len(plan["windows"]):
            raise WindowPlanError("SEGMENT_INDEX_INVALID", "segment_index is outside the saved plan.")
        if remote_only:
            event("report_request", tool="inspect_video", engine="gemini")
        before = plan["requested_analysis"]
        analysis = plan["effective_analysis"]
        if analysis["api_profile"] == "paid" and plan.get("paid_authorized") is not True:
            raise PaidAuthorizationRequired("No saved authorization for this Paid plan.")
        if force_refresh:
            if analysis["api_profile"] == "paid" and paid_authorized is not True:
                raise PaidAuthorizationRequired("Obtain approval for this additional Paid analysis.")
            if before.get("gemini_video_model") and not model_override_authorized:
                raise ModelOverrideAuthorizationRequired("Obtain approval to reuse the model override for this refresh.")
        cache_inputs = plan["cache_inputs"]
        original = {**analysis, "focus": "", **before}
        if source is not None and source != plan["source"]:
            if any(is_url(item) or is_upload_ref(item) for item in (source, plan["source"])):
                raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "Only a local file can be rebound to a new path.")
        if requested and (original | requested) != original:
            raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "A supplied parameter differs from the saved plan. Submit just analysis_key and segment_index.")

        return (analysis_key, index), partial(
            self._inspect_window, analysis_key, index, plan, cache_inputs, force_refresh,
            source if source is not None else plan["source"],
        )

    def _inspect_window(self, analysis_key, index, plan, cache_inputs, force_refresh, source, *, cache_only=False):
        began = monotonic()
        # Only URL plans have a pinned copy. Checking a local file or upload may require a full read.
        window_key = self._window_key(analysis_key, index)
        if cache_only and (not is_url(source) or not self.cache.report_json_path(window_key).is_file()):
            return None
        location = cache_inputs["source"] if is_url(source) else source
        source_kind, resolved_local, normalized_source = self._validate_source(location, offline=True)
        with stage("cache_identity"):
            stamp = media_stamp(resolved_local) if resolved_local else None
            identity = self._source_identity(source, source_kind, resolved_local, normalized_source)
            cache_inputs = dict(cache_inputs, source=normalized_source,
                                subtitle_hash=self._compute_sidecar_subtitle_hash(source_kind, resolved_local))
            if source_kind == "url" and (identity != plan["media_identity"] or not plan.get("content_identity")):
                raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "Resolved media changed or unbound. Prepare a new plan.",
                                      analysis_key=analysis_key, segment_index=index)
            recomputed = build_cache_key(**cache_inputs, confirmed_identity=identity)
        if analysis_key != recomputed:
            raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "The saved analysis inputs no longer match the plan key.",
                                  analysis_key=analysis_key, recomputed_key=recomputed, segment_index=index)
        if source_kind == "local" and source != plan["source"]:
            with operation_lock(self.cache.entry_dir(analysis_key)):
                self._rebind_plan(analysis_key, plan, source, cache_inputs)
        analysis = plan["effective_analysis"]
        profiles = self.gemini_admin()
        self._require_profile(profiles, analysis)
        context = {"analysis_key": analysis_key, "segment_index": index}
        start_sec, end_sec = plan["windows"][index - 1]
        return self._execute_analysis(
            window_key, source, source_kind, resolved_local, normalized_source,
            cache_inputs, plan["requested_analysis"], analysis, profiles, [], start_sec, end_sec, began,
            force_refresh=force_refresh, paid_authorized=plan.get("paid_authorized", False),
            selected_window=Segment(start_sec, end_sec, analysis["video_fps"]), segment_context=context,
            bound_media=plan if source_kind == "url" else None, source_stamp=stamp, cache_only=cache_only,
            local_identity=identity,
        )

    @staticmethod
    def _revision_key(inputs, identity):
        return build_cache_key(**dict(inputs, session_id="report:" + inputs["session_id"] + identity))

    def _current_report(self, inputs, target):
        """A URL locates a report, not necessarily the copy currently selected."""
        key = build_cache_key(**inputs)
        report = self.cache.load(key)
        if (inputs["engine"] == "gemini" and not inputs["segment_duration_sec"]
                and detect_platform(inputs["source"]) == "youtube"):
            return report  # Submitted by URL, with no downloaded media.
        identity, complete = target.report_binding() if target.directory.is_dir() else ("", False)
        if identity is None:
            return None
        if identity and (not report or report.analysis_capture.get("url_binding") != identity):
            # The first report can be gone while the matching revision remains.
            report = self.cache.load(self._revision_key(inputs, identity))
        if not report or report.analysis_capture.get("url_binding") != identity:
            return None
        if not identity or complete or report.analysis_capture.get("audio_analysis") == "not_analyzed":
            return report
        return None

    def _report_for_copy(self, key, inputs, identity):
        """Under the URL key lock, preserve earlier content even on an explicit refresh."""
        prior = self.cache.load(key)
        if prior and prior.analysis_capture.get("url_binding") == identity:
            return key, prior
        revision = self._revision_key(inputs, identity)
        saved = self.cache.load(revision)
        # Removing the first report must not orphan another revision.
        return (revision, saved) if prior or saved else (key, None)

    def _execute_analysis(
        self, cache_key, source, source_kind, resolved_local, normalized_source,
        cache_inputs, requested, analysis, profiles, route_warnings,
        start_sec, end_sec, began, *, paid_authorized, force_refresh=False, selected_window=None, segment_context=None,
        bound_media=None, source_stamp=None, direct=None, cache_only=False, local_identity=None, target=None,
    ):
        chosen = cache_inputs["engine"]
        resolved_res = analysis["media_resolution"]
        fps = analysis["video_fps"] or 0.0
        adaptive = analysis["adaptive_sampling"]
        active_model = analysis["gemini_video_model"]
        active_thinking = analysis["thinking_level"] if chosen == "gemini" else ""
        effective_focus = cache_inputs["focus"]
        segment_context = segment_context or {}
        identify_analysis(cache_key)
        prefs = profiles.preferences
        video = prepared = None
        with operation_lock(self.cache.entry_dir(cache_key)):
            cached = None
            if target and chosen == "gemini" and direct is None and not cache_only:
                if adaptive:
                    video = download_video(self.settings, normalized_source, target, self.runner, purpose="analysis")
                elif detect_platform(normalized_source) != "youtube":
                    prepared = self.gemini_engine.prepare_url(normalized_source, target)
                    video = prepared[0]
                if video:
                    cache_key, cached = self._report_for_copy(cache_key, cache_inputs, video.identity)
                    identify_analysis(cache_key)
            if not force_refresh:
                with stage("cache_lookup"):
                    if not video:
                        cached = direct or (self.cache.load(cache_key) if not target else None)
                if cached is not None:
                    if cached.cache_key != cache_key:
                        identify_analysis(cached.cache_key)
                    if source_kind == "upload":
                        cached.source = source.strip()
                        cached.metadata.source = source.strip()
                    elif source_kind == "local" and resolved_local is not None:
                        cached.source = normalized_source if self.settings.expose_host_paths else f"local:{resolved_local.name}"
                        cached.metadata.source = cached.source
                    with stage("report_render"):
                        payload = self._render(cached)
                    return {**self._analysis_response(payload, cached, prefs, requested, analysis, cache_hit=True,
                                                      elapsed=monotonic() - began),
                            **segment_context,
                            **({"status": cached.analysis_capture["adaptive_segments"][0]["status"]} if selected_window else {})}

            if cache_only:
                return None
            work_dir = self.cache.entry_dir(cache_key) / "work"
            receipts: list[dict] = []
            if chosen == "gemini":
                usage = Usage(profiles.root, paid_authorized=paid_authorized,
                              current_policy=profiles.current_policy, private=self.settings.public_bv_cache)
                usage.media = video
                arguments = dict(cache_key=cache_key, media_resolution=resolved_res,
                                 thinking_level=active_thinking, model=active_model,
                                 profile=profiles.credentials[analysis["api_profile"]], profile_policy=profiles.policy,
                                 usage=usage)
                if adaptive:
                    try:
                        if bound_media:
                            video = bound_video(self.settings, normalized_source, bound_media)
                            if video is None:
                                raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "Bound media missing or changed. Prepare a new plan.",
                                                      **segment_context)
                            usage.media = video
                        if video:
                            media = video.path, video.metadata
                        else:
                            media = resolved_local, media_tools.probe_video(
                                resolved_local, ffprobe_bin=self.settings.ffprobe_bin, runner=self.runner)
                        report = analyze_adaptively(
                            self.gemini_engine, normalized_source, work_dir, media=media,
                            analysis=analysis, focus=effective_focus,
                            start_sec=start_sec, end_sec=end_sec, request_receipts=receipts,
                            selected_window=selected_window, source_stamp=source_stamp, **arguments,
                        )
                    except (OperationInProgress, WindowPlanError):
                        raise
                    except Exception as exc:
                        if selected_window is None:
                            raise
                        failure = json.loads(tool_error(exc))
                        atomic_json(self._window_failure_path(cache_key), failure)
                        return {**segment_context, "cache_key": cache_key, "status": "failed",
                                "error": failure, **self._usage_fields(receipts)}
                else:
                    report = self.gemini_engine.analyze(
                        normalized_source, work_dir=work_dir, focus=effective_focus, video_fps=fps, prepared=prepared,
                        start_sec=start_sec, end_sec=end_sec, request_receipts=receipts, **arguments,
                    )
            else:
                report = self.local_engine.analyze(
                    normalized_source, target=target,
                    cache_key=cache_key,
                    work_dir=work_dir,
                    detail=analysis["detail"],
                    focus=effective_focus,
                    media_resolution=resolved_res,
                    start_sec=start_sec,
                    end_sec=end_sec,
                )

            if target and chosen == "gemini":
                report.analysis_capture["url_binding"] = video.identity if video else ""
            elif target and not report.analysis_capture.get("partial"):
                cache_key, _ = self._report_for_copy(cache_key, cache_inputs, report.analysis_capture["url_binding"])
                report.cache_key = cache_key
            if chosen == "gemini" and not adaptive:
                report.warnings.append(NATIVE_TIMESTAMP_WARNING)
                check = report.analysis_capture["timeline_validation"]
                if check["scope"]:
                    start, end = check["scope"]
                    if end > start:
                        report.analysis_capture.update(
                            estimated_frames=math.ceil(round((end - start) * fps, 8)), scope=[start, end]
                        )
            for receipt in receipts:
                receipt.update(analysis_method=analysis["analysis_method"],
                               segment_duration_sec=analysis["segment_duration_sec"])
            if not usable_report(report):
                parts = report.analysis_capture.get("adaptive_segments", [])
                failure = next((w["error"] for w in parts if w.get("error")), None) or empty_response_error()
                atomic_json(self.cache.entry_dir(cache_key) / f"failed-{failure['diagnostic_id']}.json",
                            {"error": failure, "requests": receipts, "raw_model_output": report.raw_model_output})
                if selected_window is not None:
                    atomic_json(self._window_failure_path(cache_key), failure)
                return {**segment_context, "cache_key": cache_key, "status": "failed", "error": failure,
                        "cache_hit": False, **self._usage_fields(receipts)}
            report.warnings.extend(item["warning"] for item in receipts if item.get("warning"))
            if source_kind == "local":
                report.analysis_capture["local_binding"] = [local_identity, cache_inputs["subtitle_hash"]]
            report.analysis_capture["requests"] = receipts
            report.analysis_capture["analysis_elapsed_sec"] = round(monotonic() - began, 3)
            if source_kind == "url":
                report.source = normalized_source
                report.metadata.source = normalized_source
            if source_kind == "upload":
                report.source = source.strip()
                report.metadata.source = source.strip()
            elif source_kind == "local" and not self.settings.expose_host_paths and resolved_local is not None:
                report.source = f"local:{resolved_local.name}"
                report.metadata.source = f"local:{resolved_local.name}"

            if route_warnings:
                report.warnings = route_warnings + report.warnings

            if report.analysis_capture.get("partial"):
                # An interrupted download must not hide a later retry or overwrite a good report.
                return self._partial_result(report, analysis)
            with stage("report_save"):
                self.cache.save(report)
                if selected_window is not None:
                    self._window_failure_path(cache_key).unlink(missing_ok=True)
            with stage("report_render"):
                payload = self._render(report)
            return {**self._analysis_response(payload, report, prefs, requested, analysis, cache_hit=False,
                                              elapsed=monotonic() - began),
                    **segment_context,
                    **({"status": report.analysis_capture["adaptive_segments"][0]["status"]} if selected_window else {})}

    @staticmethod
    def _window_key(analysis_key, index):
        return f"{analysis_key}-w{index}"

    def _window_failure_path(self, cache_key):
        return self.cache.entry_dir(cache_key) / "window-error.json"

    def _window_failure(self, cache_key):
        try:
            return json.loads(self._window_failure_path(cache_key).read_bytes())
        except FileNotFoundError:
            return None

    def _load_segment_plan(self, analysis_key):
        path = self.cache.entry_dir(analysis_key) / "segment-plan.json"
        try:
            saved = json.loads(path.read_bytes())
        except FileNotFoundError:
            return None
        if isinstance(saved, dict) and saved.get("schema_version") == CACHE_SCHEMA_VERSION:
            if "content_identity" in saved and not isinstance(saved.get("media_scope"), str):
                return None
            return saved
        return None

    def _rebind_plan(self, key, plan, source, inputs):
        # Both callers have verified the same full key, including any sidecar.
        plan["source"] = source
        plan["cache_inputs"] = inputs
        atomic_json(self.cache.entry_dir(key) / "segment-plan.json", plan)

    def _prepare_segments(self, analysis_key, source, snapshot, start, end, metadata):
        identify_analysis(analysis_key)
        with operation_lock(self.cache.entry_dir(analysis_key)):
            plan = self._load_segment_plan(analysis_key)
            if plan is None:
                analysis = snapshot["effective_analysis"]
                if metadata is None:
                    metadata = media_tools.probe_video(Path(source), ffprobe_bin=self.settings.ffprobe_bin, runner=self.runner)
                with stage("segment_plan"):
                    windows = segment_plan(metadata.duration_sec, start, end, analysis["segment_duration_sec"],
                                           analysis["video_fps"])
                    plan = {**snapshot, "schema_version": CACHE_SCHEMA_VERSION,
                            "windows": [[window.start, window.end] for window in windows]}
                    atomic_json(self.cache.entry_dir(analysis_key) / "segment-plan.json", plan)
            elif is_url(source):
                self._recover_binding(analysis_key, source, plan, snapshot)
            elif plan["source"] != snapshot["source"] and not is_upload_ref(snapshot["source"]):
                self._rebind_plan(analysis_key, plan, snapshot["source"], snapshot["cache_inputs"])
        return {**self.get_video_analysis_progress(analysis_key), "effective_analysis": plan["effective_analysis"]}

    def _recover_binding(self, key, url, plan, snapshot):
        """Under the plan lock, recover only identical content selected by this new request."""
        if (plan["media_identity"] != snapshot["media_identity"]
                or plan["content_identity"] != snapshot["content_identity"]
                or plan["media_scope"] != snapshot["media_scope"]):
            raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "The saved plan refers to different media.")
        if plan.get("media_store") == snapshot.get("media_store"):
            if plan["media_stamp"] == snapshot["media_stamp"]:
                return
        else:
            try:
                if bound_video(self.settings, url, plan) is not None:
                    return  # An existing, eligible binding takes precedence.
            except MediaQualificationError:
                pass  # This request has qualified the identical bytes at a different location.
        plan["media_stamp"] = snapshot["media_stamp"]
        if "media_store" in snapshot:
            plan["media_store"] = snapshot["media_store"]
        else:
            plan.pop("media_store", None)
        atomic_json(self.cache.entry_dir(key) / "segment-plan.json", plan)

    @traced
    def get_video_analysis_progress(self, analysis_key: str) -> dict[str, Any]:
        """Read a staged plan and report which windows have persisted results."""
        from .adaptive import window_time_usable

        plan = self._load_segment_plan(analysis_key)
        if plan is None:
            raise WindowPlanError("PLAN_NOT_FOUND", "No fixed-segmentation plan exists for this key.")
        plan = plan["windows"]
        windows, timeline = [], []
        for index, (start, end) in enumerate(plan, 1):
            key = self._window_key(analysis_key, index)
            report = self.cache.load(key)
            error = None
            check = {}
            rows = []
            part = {}
            if report is not None:
                part = report.analysis_capture["adaptive_segments"][0]
                check = part["timeline_validation"]
                if window_time_usable(part):
                    rows = [row for row in report.segments if row_in_window(row, start, end)]
            else:
                error = self._window_failure(key)
                if not error and self.cache.report_json_path(key).exists():
                    error = empty_response_error()
            missing = uncovered_ranges(rows, start, end)
            status = part["status"] if report else "failed" if error else "pending"
            content_available = status in ("partial", "complete")
            timeline.extend(rows)
            windows.append({
                "segment_index": index, "start_sec": start, "end_sec": end, "status": status,
                "cache_key": key if content_available or report else None, "segment_count": len(rows),
                "content_available": content_available,
                "unanalyzed_ranges": missing,
                **({"unverified_chapter_count": len(part["unverified_chapters"]),
                    "calibrated_chapters": part["calibrated_chapters"]} if "status" in part else {}),
                **({"error": error} if error else {}),
                **({"timeline_validation": check} if check else {}),
            })

        start, end = plan[0][0], plan[-1][1]
        missing = uncovered_ranges(timeline, start, end)
        return {
            "analysis_key": analysis_key, "analysis_scope": [start, end], "windows": self._safe_view(windows),
            "completed_windows": sum(window["status"] in ("partial", "complete") for window in windows),
            "failed_windows": sum(window["status"] == "failed" for window in windows),
            "pending_windows": sum(window["status"] == "pending" for window in windows),
            "content_coverage": {
                "available_windows": [[w["start_sec"], w["end_sec"]] for w in windows if w["content_available"]],
                "missing_windows": [[w["start_sec"], w["end_sec"]] for w in windows if not w["content_available"]],
            },
            "analysis_coverage": {
                "complete": not missing,
                "unanalyzed_ranges": missing,
                "covered_fraction": 1 - sum(right - left for left, right in missing) / (end - start),
            },
        }

    @stage("model_selection")
    def _require_profile(self, profiles, analysis):
        if profiles.select(analysis["api_profile"]) is None:
            raise WindowPlanError("PROFILE_POLICY_DENIED", "The saved Profile is unavailable under the current Manager policy.")
        profiles.require_enabled_model(analysis["gemini_video_model"])

    @stage("model_selection")
    def _select_gemini(self, profiles, prefs, requested, api_profile):
        profile = profiles.select(api_profile)
        if profile is None:
            raise ProfileError("The requested API Profile is unavailable under the Manager policy.")
        defaults = {**prefs, **prefs["profile_analysis"][profile.name]}
        with stage("input_validation"):
            analysis = resolve_analysis(defaults, requested, "gemini")
        profiles.require_enabled_model(analysis["gemini_video_model"])
        return analysis, profile

    @staticmethod
    def _usage_fields(receipts):
        totals = {}
        for request in receipts:
            for field, value in (request.get("tokens") or {}).items():
                totals[field] = totals.get(field, 0) + value
        return {"api_requests": receipts, "api_token_usage": totals or None,
                "estimated_cost_usd": sum(item["estimated_cost_usd"] for item in receipts)
                if receipts and all(item.get("estimated_cost_usd") is not None for item in receipts) else None}

    def _analysis_response(self, payload, report, prefs, requested, analysis, *, cache_hit, elapsed):
        capture = report.analysis_capture
        receipts = [] if cache_hit else capture.get("requests", [])
        return self._safe_view({
            **({"audio_analysis": capture["audio_analysis"]} if "audio_analysis" in capture else {}),
            **payload, "cache_hit": cache_hit, "result_status": "saved", "global_analysis_defaults": prefs,
            "requested_analysis": requested, "effective_analysis": analysis,
            **({"timeline_validation": capture["timeline_validation"]} if "timeline_validation" in capture else {}),
            "estimated_frames": capture.get("estimated_frames"), "model_frames": None,
            "adaptive_segments": [{key: value for key, value in window.items() if key != "unverified_chapters"}
                                  for window in capture.get("adaptive_segments", [])],
            "scene_cuts": capture.get("scene_cuts", []),
            "analysis_scope": capture.get("scope"), **self._usage_fields(receipts),
            "api_profiles": list(dict.fromkeys(item["profile"] for item in capture.get("requests", []) if item.get("profile"))),
            "analysis_elapsed_sec": round(elapsed, 3), "source_analysis_elapsed_sec": capture.get("analysis_elapsed_sec"),
        })

    @traced
    def read_timeline_chunk(
        self,
        cache_key: str,
        start_time: str | float | int | None = None,
        end_time: str | float | int | None = None,
        content_offset: int | None = None,
        cursor: str | None = None,
    ) -> dict[str, Any]:
        """Read by verified time, or omit the range to page through saved content in order."""
        if (start_time is None) != (end_time is None):
            raise ValueError("Supply both timestamps, or omit both to read the full report in order.")
        if cursor is not None and content_offset is not None:
            raise ValueError('Use cursor or content_offset, never both.')
        if content_offset is not None and (type(content_offset) is not int or content_offset < 0):
            raise ValueError("content_offset must be a non-negative integer.")
        start_sec = parse_timestamp(start_time) if start_time is not None else None
        end_sec = parse_timestamp(end_time) if end_time is not None else None
        chunk = self._safe_view(self.cache.read_chunk(cache_key, start_sec, end_sec))
        limit = self.settings.inline_char_limit
        if content_offset is None:
            return report_page(chunk, (start_sec, end_sec), limit, cursor)
        # Existing explicit offsets remain readable pending real connector acceptance.
        text = json.dumps(chunk, ensure_ascii=False, indent=2)
        if not content_offset and (limit is None or len(text) <= limit):
            return chunk
        if content_offset >= len(text):
            raise ValueError("content_offset is outside this report selection.")
        end = min(len(text), content_offset + (limit or len(text)))
        return {"cache_key": cache_key, "timeline_validation": chunk.get("timeline_validation"),
                "content_offset": content_offset, "next_content_offset": end if end < len(text) else None,
                "content_text": text[content_offset:end]}

    @traced
    def zoom_in_frames(
        self,
        source: str,
        start_time: str | float | int,
        end_time: str | float | int,
        *,
        count: int = 4,
        as_grid: bool = True,
        encode_base64: bool = False,
        resolution: str = "default",
        pad_sec: float = 2.0,
        image_format: str = "jpeg",
        _parsed=None,
    ) -> dict[str, Any]:
        """Extract content-aware frames or a contact sheet within the padded time window."""
        with stage("input_validation"):
            limit = 25 if as_grid else 12
            if not 1 <= count <= limit:
                mode = "a contact sheet" if as_grid else "standalone images"
                raise ZoomCountError(f"count must be between 1 and {limit} for {mode}.")
        source_kind, resolved_local, normalized_source = self._validate_source(source, offline=True)

        with stage("timestamp_validation"):
            req_start = parse_timestamp(start_time)
            req_end = parse_timestamp(end_time)
        if req_end < req_start:
            req_start, req_end = req_end, req_start

        pad = float(pad_sec)
        if not math.isfinite(pad) or pad < 0:
            raise ValueError("pad_sec must be finite and non-negative.")

        prefs = self.get_runtime_preferences()
        resolution = (resolution or "").strip().lower()
        resolved_res = "original" if resolution == "original" else normalize_media_resolution(
            None if resolution == "default" else resolution, default=prefs["media_resolution"]
        )
        if image_format not in {"jpeg", "png"}:
            raise ValueError("image_format must be jpeg or png.")
        meta = None
        if source_kind == "url":
            target = media_target(self.settings, normalized_source, _parsed)
            normalized_source, target = self._resolve_media(normalized_source, target, use_cached=True, frames_only=True)
            local_video, meta = analysis_video(self.settings, normalized_source, self.runner, target, frames_only=True)
        else:
            assert resolved_local is not None
            local_video = resolved_local

        eff_start = max(0.0, req_start - pad)
        eff_end = req_end + pad
        probed_duration = 0.0
        try:
            meta = meta or probe_video(local_video, ffprobe_bin=self.settings.ffprobe_bin, runner=self.runner)
            probed_duration = max(0.0, float(meta.duration_sec))
        except Exception:
            probed_duration = 0.0

        if probed_duration > 0:
            if req_start >= probed_duration:
                raise ValueError(
                    f"Requested start_time ({req_start:g}s) is outside video duration ({probed_duration:g}s)."
                )
            eff_end = min(eff_end, probed_duration)
            if eff_start > eff_end:
                eff_start = max(0.0, eff_end - 0.5)

        sample_end = eff_end
        if probed_duration > 0.2 and sample_end >= probed_duration - 0.05:
            sample_end = max(eff_start, round(probed_duration - 0.1, 3))

        cache_key = build_cache_key(
            normalized_source,
            engine="zoom", session_id=target.scope if source_kind == "url" else "",
            detail=f"{eff_start}-{eff_end}-{sample_end}-{count}:{as_grid}:{image_format}",
            media_resolution=resolved_res,
        )
        work_dir = self.cache.entry_dir(cache_key) / "zoom"

        with operation_lock(work_dir):
            with stage("frame_sampling"):
                timestamps, cuts = zoom_sample_timestamps(
                    self.settings.ffmpeg_bin, local_video, eff_start, eff_end, sample_end, count
                )
            images, frames, grid_path, images_base64, delivered_res = self._zoom_images(
                local_video, timestamps, work_dir, resolved_res, as_grid, image_format, encode_base64,
                eff_start, eff_end
            )

        def public_path(path: str) -> str:
            return path if self.settings.expose_host_paths else f"cache:{cache_key}/zoom/{Path(path).name}"

        if self.settings.expose_host_paths:
            public_source = source
        elif source_kind == "local" and resolved_local is not None:
            public_source = f"local:{resolved_local.name}"
        else:
            public_source = self._safe_view(source.strip())
        for frame in frames:
            pts = frame["timestamp_sec"]
            frame["in_requested_window"] = req_start <= pts <= req_end
            if req_start == req_end:
                frame["delta_sec"] = pts - req_start
        public_frames = [{**frame, "path": public_path(frame["path"])} for frame in frames]
        public_images = [{**entry, "path": public_path(entry["path"])} for entry in images]
        for entry in images_base64:
            entry["path"] = public_path(entry["path"])

        eff_window = f"[{frame_timecode(eff_start)} - {frame_timecode(eff_end)}]"
        status = "no_frames"
        if frames:
            status = "matched" if any(f["in_requested_window"] for f in frames) else "context_only"
            if eff_start == eff_end and status != "matched":
                status = "point_sample"
        return {
            "source": public_source,
            "window": eff_window,
            "requested_window": f"[{frame_timecode(req_start)} - {frame_timecode(req_end)}]",
            "requested_window_sec": [req_start, req_end], "effective_window_sec": [eff_start, eff_end],
            "status": status, "selection": "at_or_after" if eff_start == eff_end else "closed_interval",
            "effective_window": eff_window,
            "pad_sec": pad,
            "media_resolution": delivered_res,
            **({"requested_resolution": resolved_res,
                "resolution_note": "Large original frames use high grid tiles. Use as_grid=false for original size."}
               if delivered_res != resolved_res else {}),
            "frame_count": len(public_frames),
            "detected_cuts_sec": cuts,
            "frames": public_frames,
            "grid_image": public_path(grid_path) if grid_path else None,
            "images": public_images,
            "images_base64": images_base64,
        }

    def _zoom_images(self, local_video, timestamps, work_dir, resolution, as_grid, image_format, encode_base64,
                     start, end):
        wants_grid = as_grid and len(timestamps) > 1
        tile_size = MEDIA_RESOLUTION_TILES.get(resolution)
        frames = extract_frames(
            local_video,
            timestamps,
            work_dir,
            ffmpeg_bin=self.settings.ffmpeg_bin,
            runner=self.runner,
            image_format="png" if wants_grid else image_format,
            max_size=None if wants_grid else FRAME_BOUNDS.get(resolution), allow_empty=True,
        )

        # Only a point request permits the next decoded frame. Never use timeline tolerances here.
        frames = [frame for frame in frames if frame["timestamp_sec"] >= start
                  and (start == end or frame["timestamp_sec"] <= end)]
        if not frames:
            return [], [], None, [], resolution
        grid_path: str | None = None
        images = frames
        if wants_grid and len(frames) > 1:
            cols = math.ceil(math.sqrt(len(frames)))
            tile_w, tile_h = tile_size or (frames[0]["width"], frames[0]["height"])
            # Large originals remain on disk. Use the existing high preview layout before allocating a canvas.
            if resolution == "original" and tile_w * tile_h > math.prod(FRAME_BOUNDS["high"]):
                resolution = "high"
                tile_w, tile_h = MEDIA_RESOLUTION_TILES[resolution]
            extension = "jpg" if image_format == "jpeg" else "png"
            stitched = stitch_grid_sheet(
                frames,
                work_dir / f"zoom_grid.{extension}",
                cols=cols,
                tile_width=tile_w,
                tile_height=tile_h,
            )
            grid_path = str(stitched)
            images = [{
                "path": grid_path,
                **image_metadata(stitched),
                "timestamps_sec": [frame["timestamp_sec"] for frame in frames],
            }]
        elif wants_grid:
            frame = frames[0]
            path = encode_frame(Path(frame["path"]), image_format, FRAME_BOUNDS.get(resolution))
            frame.update(path=str(path), **image_metadata(path))

        encoded = [{
            "path": entry["path"],
            "mime_type": entry["mime_type"],
            "data": base64.b64encode(Path(entry["path"]).read_bytes()).decode("ascii"),
        } for entry in images] if encode_base64 else []
        return images, frames, grid_path, encoded, resolution

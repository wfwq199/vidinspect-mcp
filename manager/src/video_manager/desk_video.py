"""Desktop video analysis and media preparation using the MCP backend and FFmpeg."""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
from urllib.parse import urlsplit

from .config import Config
from .events import emit
from .operations import CREATE_NO_WINDOW, OperationError
from .video_settings import recommend_quality, selected_range


def quiet_runner(args):
    from video_mcp.processes import run_media_command

    return run_media_command(args, encoding="utf-8", errors="replace", creationflags=CREATE_NO_WINDOW)


def desktop_service(config: Config):
    from video_mcp.config import Settings
    from video_mcp.service import VideoMCPService

    existing = VideoMCPService(Settings.from_env(), runner=quiet_runner)
    settings = replace(existing.settings, cache_dir=config.data_dir / "video-cache", allow_local_files=True,
                       allowed_media_dirs=(), expose_host_paths=True)
    return existing, VideoMCPService(
        settings, runner=quiet_runner, runtime_preferences_path=existing.settings.cache_dir / "runtime_prefs.json",
    )

def prepare_source(existing, service, text: str, work: Path, *, media_file: bool, preview=True):
    from video_mcp.media import probe_video
    from video_mcp.url_fetcher import completed_media, download_video, fetch_url_metadata_and_subtitles

    if not text.strip():
        raise OperationError("请选择本机视频或填写视频 URL。")
    policy = existing if text.strip().startswith("upload:") else service
    kind, local, source = policy._validate_source(text, offline=True)
    meta = None
    settings = service.settings
    if local is None and (preview or media_file):
        def directory(url):
            return settings.cache_dir / "desktop-downloads" / hashlib.sha256(url.encode()).hexdigest()[:20]
        if not media_file or not completed_media(directory(source)):
            _, _, source = policy._validate_source(text, check_redirects=True)
    if local is None and media_file:
        local = download_video(
            source, directory(source),
            ytdlp_bin=settings.ytdlp_bin, cookies_from_browser=settings.ytdlp_cookies_from_browser, runner=quiet_runner,
        )
    if not preview:
        return kind, local, str(local) if local else source, None
    if local is not None:
        meta = probe_video(local, ffprobe_bin=settings.ffprobe_bin, runner=quiet_runner)
        source = str(local)
    else:
        try:
            meta = fetch_url_metadata_and_subtitles(
                source, work, ytdlp_bin=settings.ytdlp_bin,
                cookies_from_browser=settings.ytdlp_cookies_from_browser, runner=quiet_runner,
            ).metadata
        except Exception:
            # An explicit end time still allows a bounded native analysis.
            pass
    return kind, local, source, meta


def run_analysis(config: Config, payload: dict, *, just_probe: bool = False) -> dict:
    from dataclasses import asdict
    from video_mcp.analysis_preferences import resolve_analysis
    from video_mcp.adaptive import Segment, saved_window_responses, segment_plan
    from video_mcp.cache import report_content
    from video_mcp.gemini_diagnostics import redact_error
    from video_mcp.gemini_profiles import ProfileError
    from .history import chapter_count, save_job

    config.data_dir.mkdir(parents=True, exist_ok=True)
    existing, service = desktop_service(config)
    requests = {
        key: payload[field] for key, field in (
            ("video_fps", "fps"), ("media_resolution", "resolution"), ("adaptive_sampling", "adaptive"),
            ("gemini_video_model", "gemini_video_model"), ("thinking_level", "thinking_level"),
            ("api_profile", "api_profile"), ("segment_duration_sec", "segment_duration_sec"),
        ) if payload.get(field) is not None
    }
    asked_source = str(payload.get("source", "")).strip()
    began = monotonic()
    stage = "API Profile"
    with TemporaryDirectory(prefix="video-", dir=config.data_dir) as temporary:
        try:
            registry = service.gemini_admin()
            prefs = registry.preferences
            api_profile = requests.get("api_profile")
            if not just_probe:
                registry.select(api_profile)
            profile = api_profile or registry.policy["default_api_profile"]
            defaults = {**prefs, **prefs["profile_analysis"][profile]}
            analysis = resolve_analysis(defaults, requests, "gemini")
            stage = "媒体元数据"
            kind, _, source, metadata = prepare_source(
                existing, service, asked_source, Path(temporary),
                media_file=analysis["adaptive_sampling"] and not just_probe, preview=just_probe,
            )
            category = payload.get("category") or "普通视频"
            if not just_probe:
                selected_range(payload.get("start", ""), payload.get("end", ""), 0, allow_unknown=True)
                stage = "Gemini 音视频分析"
                focus = str(payload.get("focus", ""))
                if category not in ("普通视频", "自定义"):
                    focus = f"{focus}\n视频类型：{category}".strip()
                result = service.inspect_video(
                    source, engine="gemini", _snapshot=registry, paid_authorized=payload.get("paid_authorized", False),
                    focus=focus,
                    start_time=payload.get("start"), end_time=payload.get("end"),
                    force_refresh=bool(payload.get("force_refresh")), **requests,
                )
                if result.get("status") == "failed":
                    failure = result["error"]
                    raise OperationError(f"{failure['message']} ({failure['diagnostic_id']})")
                cached = service.cache.load(result["cache_key"])
                if cached is None:
                    raise OperationError("分析完成但没有读取到时间轴。")
                analysis = result["effective_analysis"]
                metadata = cached.metadata
            duration = metadata.duration_sec if metadata else 0
            start, end = selected_range(payload.get("start", ""), payload.get("end", ""), duration,
                                        allow_unknown=not analysis["adaptive_sampling"])
            windows = []
            if analysis["adaptive_sampling"]:
                windows = segment_plan(duration or end, start, end, analysis["segment_duration_sec"], analysis["video_fps"])
            elif end is not None:
                windows = [Segment(start, end, analysis["video_fps"])]
            report = {
                "mode": payload.get("mode") or "自定义", "adaptive": analysis["adaptive_sampling"],
                "fps": analysis["video_fps"], "resolution": analysis["media_resolution"], "kind": kind,
                "source_label": urlsplit(asked_source).hostname if kind == "url" else
                    ("私有上传" if kind == "upload" else Path(asked_source).name),
                "duration": duration or None, "source_fps": (metadata.fps or None) if metadata else None,
                "scope": [start, end], "plan": [asdict(w) for w in windows],
                "planned_windows": len(windows) if windows else 1,
                "estimated_frames": sum(w.frames for w in windows) if windows else None,
                "scene_cuts": [],
                "local_analysis_frames": 0, "model_frames": None, "requests": [],
            }
            if just_probe:
                report["recommendation"] = recommend_quality(category, duration,
                    report["source_fps"] or 0)
                return report
            check = result.get("timeline_validation")
            if check:
                report["timeline_validation"] = check
            if "analysis_coverage" in result:
                report["analysis_coverage"] = result["analysis_coverage"]
            content = report_content(cached)
            if "analysis_status" in content:
                report["analysis_status"] = content["analysis_status"]
            # Preserve unstructured text in the local job even when no chapter parses.
            originals = saved_window_responses(cached)
            if not originals and content.get("raw_model_output"):
                originals = {None: cached.raw_model_output}
            report["original_texts"] = []
            for bounds, raw in originals.items():
                try:
                    structured = isinstance(json.loads(raw), dict)
                except ValueError:
                    structured = False
                if not structured:
                    report["original_texts"].append({"window": bounds, "text": redact_error(raw)})
            parts = result["adaptive_segments"]
            for index, part in enumerate(report["plan"]):
                if index < len(parts):
                    part.update(parts[index])
                elif parts:
                    part["skipped"] = True
            generated = len(result["api_requests"])
            if not result["cache_hit"]:
                generated += sum(w.get("error", {}).get("stage") == "generate_content" for w in parts)
            hits = sum(w.get("status") in ("complete", "partial") for w in parts) if parts else 1
            report.update({
                "generate_requests": generated,
                "elapsed": round(monotonic() - began, 2), "timeline": content["segments"], "unverified_chapters": content.get("unverified_chapters", []),
                "cache_hits": hits if result["cache_hit"] else 0, "scope": result["analysis_scope"] or [start, end],
                "estimated_frames": result["estimated_frames"], "requests": result["api_requests"],
                "api_profiles": result["api_profiles"],
                "estimated_cost_usd": result["estimated_cost_usd"],
                "global_analysis_defaults": result["global_analysis_defaults"],
                "requested_analysis": result["requested_analysis"], "effective_analysis": result["effective_analysis"],
                "scene_cuts": result["scene_cuts"],
                "segments": [{"time": result["analysis_scope"] or [start, end], "fps": result["video_fps"],
                              "summary": cached.summary, "audio": cached.music_overview,
                              "cache_key": result["cache_key"], "cache_hit": result["cache_hit"]}],
            })
            report["chapter_count"] = chapter_count(report)
            report["job_id"] = save_job(config.data_dir, report)
            status = "视频分析完成" if content.get("analysis_status", {}).get("content_completed", True) else "视频分析部分完成"
            emit(config.data_dir, "analysis",
                 f"{status} · {report['mode']} · {kind} · {generated} 次模型请求")
            return report
        except Exception as exc:
            emit(config.data_dir, "analysis", f"视频分析失败 · {stage} · {type(exc).__name__}")
            if isinstance(exc, OperationError):
                raise
            if isinstance(exc, (ValueError, ProfileError)):
                raise OperationError(str(exc)) from exc
            status = getattr(exc, "code", None)
            label = {400: "请求参数错误", 401: "认证失败", 403: "权限不足", 404: "模型或视频资源不可用",
                     429: "配额不足", 503: "Gemini 暂不可用"}.get(status, type(exc).__name__)
            raise OperationError(f"{stage}失败（{label}）。") from exc


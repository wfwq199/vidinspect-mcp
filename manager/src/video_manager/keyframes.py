"""Desktop keyframe extraction and second-pass still image analysis."""

from __future__ import annotations

from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import re
import uuid

from .desk_video import desktop_service, prepare_source
from .events import emit
from .history import save_job
from .operations import OperationError
from .video_settings import selected_range


def extract(config, payload: dict) -> dict:
    from video_mcp.adaptive import scene_and_motion
    from video_mcp.media import compute_sample_timestamps, stitch_grid_sheet
    from video_mcp.models import parse_timestamp

    existing, service = desktop_service(config)
    config.data_dir.mkdir(parents=True, exist_ok=True)
    began = monotonic()
    with TemporaryDirectory(prefix="frames-", dir=config.data_dir) as temporary:
        kind, local, source, metadata = prepare_source(existing, service, payload["source"], Path(temporary), media_file=True)
        if local is None or metadata is None or metadata.duration_sec <= 0:
            raise OperationError("未能读取视频时长或本地媒体。")
        start, end = selected_range(payload.get("start", ""), payload.get("end", ""), metadata.duration_sec)
        count = int(payload.get("count", 6))
        if count < 1:
            raise OperationError("关键帧数量必须大于零。")
        manual = str(payload.get("points", "")).strip()
        if manual:
            try:
                points = sorted({parse_timestamp(value.strip())
                                 for value in re.split(r"[,，、\n]+", manual) if value.strip()})
            except (TypeError, ValueError) as exc:
                raise OperationError("关键帧时间格式无效。") from exc
            if not points or any(not start <= point < end for point in points):
                raise OperationError("请填写当前时间范围内的时间点。")
            cuts = []
        else:
            cuts, _ = scene_and_motion(service.settings.ffmpeg_bin, local, start, end)
            points = []
            if cuts:
                slots = min(len(cuts), count)
                points = [cuts[round(i * (len(cuts) - 1) / max(1, slots - 1))] for i in range(slots)]
            for candidate in compute_sample_timestamps(start, max(start, end - 0.12), count):
                if len(points) >= count:
                    break
                if not any(abs(candidate - point) < 0.08 for point in points):
                    points.append(candidate)
            points.sort()
        frames = []
        for point in points:
            result = service.zoom_in_frames(
                source, point, point, count=1, as_grid=False, resolution="high", pad_sec=0
            )
            for frame in result["frames"]:
                if not start <= frame["timestamp_sec"] <= end:
                    continue
                frames.append({**frame, "requested_sec": point,
                               "detected_cut": not manual and any(abs(point - cut) < 0.001 for cut in cuts)})
        if not frames:
            raise OperationError("没有提取到可读取的帧。")
        grid = None
        if len(frames) > 1:
            destination = config.data_dir / "keyframes" / f"contact-{uuid.uuid4().hex}.png"
            destination.parent.mkdir(parents=True, exist_ok=True)
            grid = str(stitch_grid_sheet(frames, destination, cols=3, tile_width=480, tile_height=270))
        report = {
            "kind": kind, "source_label": local.name if kind == "local" else ("私有上传" if kind == "upload" else "在线视频"),
            "scope": [start, end], "frames": frames, "grid": grid, "frame_count": len(frames),
            "elapsed": round(monotonic() - began, 2), "analysis_id": payload.get("analysis_id"),
        }
        report["job_id"] = save_job(config.data_dir, report, kind="frames", analysis_id=report["analysis_id"])
        emit(config.data_dir, "analysis", f"关键帧提取完成 · {len(frames)} 帧")
        return report


def analyze_frame(config, payload: dict) -> dict:
    import mimetypes
    from google.genai import types
    from video_mcp.gemini_diagnostics import GeminiDiagnostics
    from video_mcp.gemini_profiles import PaidAuthorizationRequired, ProfileError, client_for
    from video_mcp.gemini_usage import Usage, generate

    _, service = desktop_service(config)
    settings = service.settings
    prefs = service.get_runtime_preferences()
    path = Path(payload.get("path", "")).resolve()
    if not path.is_relative_to(settings.cache_dir.resolve()) or not path.is_file():
        raise OperationError("请选择 Manager 已存储的关键帧。")
    mime = mimetypes.guess_type(path.name)[0]
    if mime not in {"image/png", "image/jpeg"}:
        raise OperationError("关键帧应为 PNG 或 JPEG。")
    began = monotonic()
    timestamp = float(payload["timestamp"])
    registry = service.gemini_admin()
    api_profile = payload.get("api_profile") or None
    usage = Usage(registry.root, paid_authorized=payload.get("paid_authorized", False),
                  current_profiles=service.gemini_admin)
    try:
        profile = registry.select(api_profile)
        if profile is None:
            raise OperationError("当前 API Profile 不可用。")
        model = registry.require_enabled_model(prefs["profile_analysis"][profile.name]["gemini_video_model"])
        contents = [types.Part.from_bytes(data=path.read_bytes(), mime_type=mime),
                    f"用中文分析这张来自原视频 {timestamp:.3f} 秒的静帧。只描述可见内容。"
                    f"关注方向：{payload.get('focus', '')}"]
        diagnostics = GeminiDiagnostics(model, profile, usage)
        if profile.name == "paid":
            usage.preflight_paid(model, registry.policy)
        with diagnostics.stage("client_init"):
            client = client_for(profile)
        try:
            response, receipt = generate(client, model, contents, types.GenerateContentConfig(),
                                         profile=profile, policy=registry.policy, usage=usage)
        finally:
            with diagnostics.stage("client_close", cleanup=True):
                client.close()
    except PaidAuthorizationRequired:
        raise OperationError("复析静帧前，请在视频分析页明确选择 Paid Profile。") from None
    except ProfileError as exc:
        raise OperationError(str(exc)) from None
    report = {"summary": response.text, "timestamp": timestamp, "requests": [receipt],
              "estimated_cost_usd": receipt["estimated_cost_usd"], "api_profiles": [receipt["profile"]],
              "analysis_id": payload.get("analysis_id"), "elapsed": round(monotonic() - began, 2)}
    report["job_id"] = save_job(config.data_dir, report, kind="image", analysis_id=report["analysis_id"])
    return report

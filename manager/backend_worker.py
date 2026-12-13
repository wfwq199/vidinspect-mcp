"""Separate process for Gemini validation and other operations using the MCP runtime."""

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT / "src"))

from video_manager.config import Config
from video_manager.operations import OperationError


def analysis_preferences(operation, payload):
    from video_mcp.analysis_preferences import ANALYSIS_FIELDS
    from video_mcp.config import Settings
    from video_mcp.service import VideoMCPService

    settings = Settings.from_env()
    service = VideoMCPService(settings)
    try:
        if operation == "save-analysis-settings":
            return service.update_runtime_preferences(profile_analysis=payload.get("profile_analysis"),
                                                      detail=payload.get("detail"),
                                                      **{key: payload.get(key) for key in ANALYSIS_FIELDS})
        if operation == "reset-analysis-settings":
            return service.update_runtime_preferences(reset_analysis=True)
        return service.get_runtime_preferences()
    except (ValueError, TypeError, OSError) as exc:
        raise OperationError(f"全局分析配置更新失败（{exc if isinstance(exc, ValueError) else type(exc).__name__}）。") from exc


def _video_error(operation, exc, fallback):
    if operation not in {"probe-video", "analyze", "keyframes"} or exc is None:
        return fallback
    try:
        from video_mcp.tool_diagnostics import outbound_hint
    except ImportError:  # Older server installations have no proxy guidance.
        return fallback
    if getattr(exc, "video_stage", None) == "media_cache":
        if getattr(exc, "busy", False):
            return "视频缓存正被占用。请关闭占用该文件的程序，稍后手动再试。无需修改权限。"
        return "无法读取或保存视频缓存。请检查当前 Windows 账户对该视频的访问权限，保留原文件。"
    return outbound_hint(exc, chinese=True) or fallback


def main():
    sys.stdin.reconfigure(encoding="utf-8")
    sys.stdout.reconfigure(encoding="utf-8")
    parser = argparse.ArgumentParser()
    parser.add_argument("--config", type=Path, required=True)
    parser.add_argument("operation", choices=("probe-video", "analyze",
                                               "keyframes", "analyze-frame", "analysis-settings",
                                               "save-analysis-settings", "reset-analysis-settings",
                                               "model-overview", "model-policy", "model-save-key",
                                               "model-test-key", "model-check", "model-default"))
    args = parser.parse_args()
    try:
        config = Config.load(args.config)
        sys.path.insert(1, str(config.project))
        payload = json.load(sys.stdin)
        if args.operation.startswith("model-"):
            from video_manager.model_admin import administer

            result = administer(config, args.operation, payload)
        elif args.operation in {"keyframes", "analyze-frame"}:
            from video_manager.keyframes import analyze_frame, extract

            result = (extract if args.operation == "keyframes" else analyze_frame)(config, payload)
        elif args.operation.endswith("analysis-settings"):
            result = analysis_preferences(args.operation, payload)
        else:
            from video_manager.desk_video import run_analysis

            result = run_analysis(config, payload, just_probe=args.operation == "probe-video")
    except OperationError as exc:
        result = {"error": _video_error(args.operation, exc.__cause__, str(exc))}
    except ModuleNotFoundError as exc:
        result = {"error": f"项目 Python 缺少模块（{exc.name}）。"}
    except Exception as exc:
        result = {"error": _video_error(args.operation, exc, f"后端操作失败（{type(exc).__name__}）。")}
    print(json.dumps(result, ensure_ascii=True))


if __name__ == "__main__":
    main()

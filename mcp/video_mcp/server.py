"""Official MCP STDIO and Streamable HTTP with OAuth and private uploads."""

from __future__ import annotations

import argparse
import json
import os
import socket
import sys
from contextlib import asynccontextmanager
from dataclasses import replace
from typing import Annotated, Any, Literal
from urllib.parse import urlsplit

from pydantic import Field

from . import __version__
from .analysis_tasks import completed
from .cache import report_json
from .config import Settings, VALID_MEDIA_RESOLUTIONS, VALID_THINKING_LEVELS, parse_dir_list, use_project_settings
from .gemini_profiles import ModelOverrideAuthorizationRequired, PaidAuthorizationRequired, model_id
from .http_app import (
    VideoHttpASGIApp,
    build_redacted_uvicorn_log_config,
)
from .security import expand_allowed_hosts, is_loopback_host
from .service import VideoMCPService
from .tool_descriptions import inspect_description, READ_TIMELINE_DESCRIPTION
from .url_fetcher import parse_source
from .models import parse_timestamp
from .native_delivery import NativeDelivery, event, https_origin
from .tool_diagnostics import stage
from .web_login import SingleUserOAuthProvider


# Local MCP HTTP fixture, including cold startup. Web timing still needs validation.
SYNC_WAIT_SECONDS = 0.7
PROGRESS_WAIT_SECONDS = 15


def _activity(invoking: str, invoked: str) -> dict[str, str]:
    """Describe a tool call in ChatGPT, without implying a background task finished."""
    return {"openai/toolInvocation/invoking": invoking, "openai/toolInvocation/invoked": invoked}


def _build_tool_annotations(
    *,
    read_only: bool = True,
    destructive: bool = False,
    idempotent: bool = True,
    open_world: bool = True,
) -> Any:
    from mcp.types import ToolAnnotations

    return ToolAnnotations(
        read_only_hint=read_only,
        destructive_hint=destructive,
        idempotent_hint=idempotent,
        open_world_hint=open_world,
    )


def _build_transport_security(
    *,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
    disable_host_check: bool = False,
) -> Any | None:
    """Build TransportSecuritySettings when exposing Streamable HTTP behind a domain or proxy."""
    if not disable_host_check and not allowed_hosts and not allowed_origins:
        return None
    from mcp.server.transport_security import TransportSecuritySettings

    if disable_host_check:
        return TransportSecuritySettings(enable_dns_rebinding_protection=False)

    kwargs: dict[str, Any] = {"enable_dns_rebinding_protection": True}
    if allowed_hosts:
        kwargs["allowed_hosts"] = expand_allowed_hosts(allowed_hosts)
    if allowed_origins:
        origins = [o.strip() for raw in allowed_origins for o in raw.split(",") if o.strip()]
        if origins:
            kwargs["allowed_origins"] = origins
    return TransportSecuritySettings(**kwargs)


def _derive_public_base_url(
    explicit_url: str,
    *,
    allowed_hosts: list[str],
    host: str,
    port: int,
) -> str:
    if explicit_url.strip():
        return explicit_url.strip().rstrip("/")
    for raw in allowed_hosts:
        for item in raw.split(","):
            entry = item.strip()
            if entry:
                clean = entry[:-2] if entry.endswith(":*") else entry
                return f"https://{clean}"
    return f"http://{host}:{port}"


def build_mcp_server(service: VideoMCPService, *, delivery=None, portal_available: bool = True) -> Any:
    from mcp.server.mcpserver import MCPServer
    from mcp.server.mcpserver.exceptions import ToolError
    from mcp.types import CallToolResult, ImageContent, TextContent
    from pydantic import ValidationError

    from .tool_diagnostics import FreeOverrideAuthorizationRequired, WindowPlanError, tool_error

    mode = delivery.mode if delivery else "off"

    class VideoToolError(ToolError):
        """Body already converted to safe, client-facing JSON."""

    class VideoServer(MCPServer):
        async def call_tool(self, name, arguments, *args, **kwargs):
            try:
                if delivery and name in {"inspect_video", "probe_video", "get_video_analysis_progress",
                                         "read_timeline_chunk", "zoom_in_frames"}:
                    event("tool", tool=name, explicit_engine="engine" in (arguments or {}))
                if name == "inspect_video" and isinstance(arguments, dict):
                    index = arguments.get("segment_index")
                    if index is not None and type(index) is not int:
                        raise VideoToolError(tool_error(WindowPlanError(
                            "SEGMENT_INDEX_INVALID", "segment_index must be an integer starting at 1.")))
                return await super().call_tool(name, arguments, *args, **kwargs)
            except Exception as exc:
                if name not in {"create_video_upload", "inspect_video", "probe_video", "zoom_in_frames", "read_timeline_chunk", "get_video_analysis_progress"}:
                    raise
                cause = exc.__cause__
                if isinstance(cause, ValidationError) or isinstance(exc, ValidationError):
                    rejected = ValueError("Invalid tool arguments.")
                    rejected.video_stage = "input_validation"
                    body = tool_error(rejected)
                elif isinstance(exc, VideoToolError):
                    body = str(exc)
                elif isinstance(cause, VideoToolError):
                    body = str(cause)
                else:
                    raise
                failure = json.loads(body)
                if delivery:
                    event("failed", tool=name, error_code=failure["error_code"],
                          diagnostic_id=failure["diagnostic_id"])
                return CallToolResult(is_error=True, structured_content=failure,
                                      content=[TextContent(type="text", text=body)])

    mcp = VideoServer("vidinspect-mcp", version=__version__)
    ro = _build_tool_annotations()
    analyze = _build_tool_annotations(read_only=False, idempotent=False)
    ro_local = _build_tool_annotations(open_world=False)
    ro_ticket = _build_tool_annotations(idempotent=False, open_world=False)

    def inspect_video(
        source: str | None = None,
        engine: str | None = None,
        api_profile: Literal["free", "paid"] | None = None,
        detail: Annotated[Literal["low", "balanced", "high"] | None, Field(
            description="仅本地引擎使用。low、balanced、high 分别每 60、30、15 秒汇总一次。已有字幕时 low 可跳过视频下载。"
        )] = None,
        focus: str | None = None,
        force_refresh: bool = False,
        media_resolution: Annotated[Literal["low", "medium", "high"] | None, Field(
            description="视频分辨率。省略时沿用当前默认设置。"
        )] = None,
        video_fps: float | None = None,
        start_time: str = "",
        end_time: str = "",
        adaptive_sampling: bool | None = None,
        segment_duration_sec: int | None = None,
        analysis_key: str | None = None,
        segment_index: int | None = None,
        gemini_video_model: Annotated[str | None, Field(description=(
            "本次使用的 Gemini 模型 ID。通常省略，沿用当前方案的默认模型。"
        ))] = None,
        model_override_authorized: Annotated[bool, Field(description=(
            "仅在用户明确同意本次换用指定模型后设为 true。"
        ))] = False,
        paid_authorized: Annotated[bool, Field(description=(
            "仅在说明费用影响并单独获得用户付费授权后设为 true。"
        ))] = False,
        thinking_level: str | None = None,
        free_override_authorized: Annotated[bool, Field(strict=True, description=(
            "仅在用户明确选择本次使用 Free 时设为 true，并传 api_profile='free'。默认 Paid 时改用 Free 必须确认。"
        ))] = False,
    ) -> str:
        try:
            planned = analysis_key is not None or segment_index is not None
            selected = engine.strip().lower() if engine is not None else "default"
            if selected not in {"default", "auto", "gemini", "local", "chatgpt"}:
                raise ValueError("Unknown video engine.")
            if planned:
                if selected == "chatgpt":
                    raise WindowPlanError("PLAN_PARAMETER_MISMATCH", "A saved segment requires its original engine.")
            else:
                if source is None:
                    raise ValueError("Provide a video source.")
                parsed = parse_source(source, remote_only=bool(delivery))
                source = parsed.url
                if selected == "chatgpt" or (mode == "default" and selected == "default" and parsed.bv):
                    if not delivery:
                        raise ValueError("ChatGPT media delivery is disabled on this endpoint.")
                    if not parsed.public_id:
                        raise ValueError("Use a public Bilibili BV video without credentials or unknown parameters, "
                                         "optionally with one positive p parameter.")
                    options = dict(api_profile=api_profile, detail=detail, force_refresh=force_refresh,
                                   media_resolution=media_resolution, video_fps=video_fps,
                                   adaptive_sampling=adaptive_sampling, segment_duration_sec=segment_duration_sec,
                                   gemini_video_model=gemini_video_model, thinking_level=thinking_level,
                                   model_override_authorized=model_override_authorized, paid_authorized=paid_authorized,
                                   free_override_authorized=free_override_authorized)
                    conflicts = [k for k, v in options.items() if v is not None and v is not False and v != ""]
                    if conflicts:
                        raise ValueError("Report options conflict with media delivery: " + ", ".join(conflicts))
                    with stage("timestamp_validation"):
                        start = parse_timestamp(start_time) if start_time else 0
                        end = parse_timestamp(end_time) if end_time else None
                        if end is not None and end <= start:
                            raise ValueError("end_time must be later than start_time.")
                    return json.dumps(delivery.prepare(parsed, start, end), ensure_ascii=False)
            if gemini_video_model is not None:
                gemini_video_model = model_id(gemini_video_model)
                if not model_override_authorized:
                    raise ModelOverrideAuthorizationRequired("Obtain explicit user approval before overriding the Profile's model.")
            if api_profile == "paid" and not paid_authorized:
                raise PaidAuthorizationRequired("Explain the cost impact and obtain separate Paid authorization.")
            # Check the same policy snapshot used for routing. Existing windows use their pinned plan.
            snapshot = None
            if api_profile == "free" and analysis_key is None and segment_index is None:
                snapshot = service.gemini_admin()
            identity, execute = service.prepare_analysis(
                _snapshot=snapshot, _parsed=None if planned else parsed,
                remote_only=bool(delivery),
                source=source,
                engine=engine,
                api_profile=api_profile,
                detail=detail,
                focus=focus,
                force_refresh=force_refresh,
                media_resolution=media_resolution,
                video_fps=video_fps,
                adaptive_sampling=adaptive_sampling,
                segment_duration_sec=segment_duration_sec,
                staged_segments=True,
                analysis_key=analysis_key,
                segment_index=segment_index,
                paid_authorized=paid_authorized,
                model_override_authorized=model_override_authorized,
                gemini_video_model=gemini_video_model,
                thinking_level=thinking_level,
                start_time=start_time or None,
                end_time=end_time or None,
            )
            if snapshot is not None and snapshot.policy["default_api_profile"] == "paid" and not free_override_authorized:
                raise FreeOverrideAuthorizationRequired("Manager 默认使用 Paid，改用 Free 需要用户明确同意。尚未提交任务。")
            tasks = service.analysis_tasks
            cached = None
            if not force_refresh and tasks.try_cache_first(identity, planned=planned):
                cached = execute(cache_only=True)
            result = completed(cached) if cached else tasks.submit(
                identity, execute, force_refresh=force_refresh, source=source, wait_seconds=SYNC_WAIT_SECONDS)
            if result.get("status") == "failed":
                result = service._safe_view(result)
        except Exception as exc:
            raise VideoToolError(tool_error(exc, source)) from None
        return json.dumps(result, ensure_ascii=False, indent=2)

    inspect_video.__doc__ = inspect_description(mode, portal_available=portal_available)
    mcp.tool(annotations=analyze, title="分析视频", meta=_activity(
        "正在分析视频", "已请求视频分析"))(inspect_video)

    @mcp.tool(annotations=ro, title="检查视频信息", meta=_activity(
        "正在检查视频信息", "已检查视频信息"))
    def probe_video(source: str, history_only: bool = False, history_offset: int = 0) -> str:
        """检查视频信息和已有报告。可直接传完整 BV 号。
        history_only=true 只查本机缓存，不联网；短链接可用默认模式解析跳转并查时长等元数据。
        cached_reports 按保存时间从新到旧列出，每页 10 条。需要更多时把 next_history_offset 传入 history_offset。
        用 read_timeline_chunk(cache_key=...) 阅读相关报告，按内容和时间范围判断是否够用。覆盖完整仅指报告范围。查询不调用 Gemini。
        查完即结束此步骤。转入分析时切换活动提示，不再显示查询历史。"""
        try:
            source = parse_source(source, remote_only=bool(delivery)).url
            result = service.probe_video(source, history_only=history_only, history_offset=history_offset)
        except Exception as exc:
            raise VideoToolError(tool_error(exc, source)) from None
        return json.dumps(result, ensure_ascii=False, indent=2)

    @mcp.tool(annotations=ro_local, title="查询视频分析进度", meta=_activity(
        "正在查询视频分析进度", "已查询视频分析进度"))
    def get_video_analysis_progress(analysis_key: str | None = None, task_id: str | None = None) -> str:
        """查询视频分析进度。默认手动查询，提交后不主动调用。用户每次询问只查一次，用原 task_id，不重复提交。
        单任务每次最多等 15 秒，成功或失败即返回。仍在排队或运行就简报当前阶段和已用时间，结束本轮。
        仅当用户明确要求“等到完成”或“自动查询”时，才用原 task_id 连续查询，保留工具活动提示，不反复发正文。成功或失败就停止续查。
        result_status=partial 时直接使用本次 markdown 和 warnings，说明缺失内容，停止续查，不自动重试。
        已保存且需要报告时，用 cache_key 调用 read_timeline_chunk。查分段计划的完成情况只传 analysis_key，不循环查询计划。
        Free 遇 503 可建议稍后再试，或经用户同意改用当前项目有额度的其他免费模型。不要自动重试或换模型。
        Free 因限流、配额或服务繁忙失败时，若用户未拒绝付费，主动说明还可在已启用 Paid 时另试付费分析。可能收费且不保证成功，须先单独获准，不能自动切换。
        完成或失败的任务记录保留 7 天，报告另有保存期限。"""
        try:
            if (task_id is None) == (analysis_key is None):
                raise ValueError("Provide exactly one of task_id and analysis_key.")
            if task_id is None:
                result = service.get_video_analysis_progress(analysis_key)
            else:
                result = service._safe_view(service.analysis_tasks.wait_progress(task_id, PROGRESS_WAIT_SECONDS))
                if result["status"] == "completed" and "analysis_key" in result and "segment_index" not in result:
                    result.update(service.get_video_analysis_progress(result["analysis_key"]))
        except Exception as exc:
            raise VideoToolError(tool_error(exc)) from None
        return json.dumps(result, ensure_ascii=False, indent=2)

    def read_timeline_chunk(cache_key: str, start_time: str | None = None, end_time: str | None = None,
                            content_offset: int | None = None, cursor: str | None = None) -> str:
        try:
            result = service.read_timeline_chunk(cache_key=cache_key, start_time=start_time, end_time=end_time,
                                                 content_offset=content_offset, cursor=cursor)
        except Exception as exc:
            raise VideoToolError(tool_error(exc)) from None
        return report_json(result)

    read_timeline_chunk.__doc__ = READ_TIMELINE_DESCRIPTION
    # The JSON text is the full result. Disable the SDK's duplicate structured copy.
    mcp.tool(annotations=ro_local, structured_output=False, title="读取视频分析报告",
             meta=_activity("正在读取视频分析报告", "已读取视频分析报告"))(read_timeline_chunk)

    @mcp.tool(annotations=ro, structured_output=False, title="提取视频关键帧",
              meta=_activity("正在提取视频关键帧", "已提取视频关键帧"))
    def zoom_in_frames(
        source: str,
        start_time: str,
        end_time: str,
        count: int = 4,
        as_grid: bool = True,
        return_images: bool = True,
        resolution: str = "default",
        pad_sec: float = 2.0,
        image_format: Literal["jpeg", "png"] = "jpeg",
    ) -> list[Any]:
        """查看真实画面、核对时间点或辨认屏幕文字。传入 source、start_time 和 end_time，时间示例为 00:01:20。
        默认返回 4 帧拼图，前后各扩展 2 秒。严格限定范围用 pad_sec=0。拼图最多 25 帧，单图最多 12 帧。
        全片抽帧可能集中在少数镜头。检查返回的时间戳，按需分多次补查空白区间和关键事件。
        找短镜头时，先用 count=12 看较大范围，再围绕匹配画面或 detected_cuts_sec 缩小范围复查。
        图片按时间排列，时间戳见文字信息。切点使用原片时间，部分镜头可能未被抽中。
        看原尺寸单图用 as_grid=false 和 resolution="original"。默认 JPEG，需要无损图用 image_format="png"。

        默认返回图片，请在本次调用中查看原始图片块（native image）。在 ChatGPT 中优先遍历 result.content_items，
        按顺序用 image(block) 等方式输出图片块。仅当 result.content 是数组时才遍历它。只需时间等信息时用 return_images=false。"""
        try:
            parsed = parse_source(source, remote_only=bool(delivery))
            result = service.zoom_in_frames(
                source=parsed.url, _parsed=parsed,
                start_time=start_time,
                end_time=end_time,
                count=count,
                as_grid=as_grid,
                encode_base64=return_images,
                resolution=resolution,
                pad_sec=pad_sec,
                image_format=image_format,
            )
            images = result.pop("images_base64", [])
            blocks: list[Any] = [TextContent(type="text", text=json.dumps(result, ensure_ascii=False, indent=2))]
            for img in images:
                blocks.append(
                    ImageContent(type="image", data=img["data"], mime_type=img["mime_type"])
                )
            return blocks
        except Exception as exc:
            raise VideoToolError(tool_error(exc, source)) from None

    if delivery:
        return mcp

    def create_video_upload(valid_minutes: int = 15) -> str:
        """用户要分析本地视频时，生成一次性上传链接。把完整 upload_url（含 #ticket）交给用户，保留 upload_id 供查询。默认 15 分钟有效。"""
        if not portal_available:
            raise VideoToolError(json.dumps({
                "error_code": "UPLOAD_PORTAL_UNAVAILABLE",
                "message": "此入口没有上传门户，请使用已配置并获授权的普通上传服务。",
            }, ensure_ascii=False))
        result = service.create_video_upload(valid_minutes=valid_minutes)
        return json.dumps(result, ensure_ascii=False, indent=2)

    if not portal_available:
        create_video_upload.__doc__ = "此入口没有上传门户，无法签发上传链接。"
    mcp.tool(annotations=ro_ticket)(create_video_upload)

    @mcp.tool(annotations=ro_local)
    def get_video_upload_status(upload_id: str) -> str:
        """用创建上传链接时返回的 upload_id 查上传状态。就绪后，把 source_ref（upload:<id>）原样作为视频工具的 source。"""
        result = service.get_video_upload_status(upload_id=upload_id)
        return json.dumps(result, ensure_ascii=False, indent=2)

    @mcp.tool(annotations=ro_local)
    def check_environment() -> str:
        """排查运行环境或授权问题时使用。检查 Python、FFmpeg、yt-dlp、Deno、依赖、OAuth 和 Free/Paid 配置。普通分析可直接调用 inspect_video。"""
        return json.dumps(service.check_environment(portal_available=portal_available), ensure_ascii=False, indent=2)

    return mcp


def build_streamable_http_asgi_app(
    mcp: Any,
    service: VideoMCPService,
    *,
    host: str = "127.0.0.1",
    streamable_http_path: str = "/mcp",
    stateless_http: bool = False,
    json_response: bool = False,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
    disable_host_check: bool = False,
    auth_token: str = "",
    oauth_provider: SingleUserOAuthProvider | None = None,
    mcp_only: bool = False,
    delivery: NativeDelivery | None = None,
) -> Any:
    """Build Streamable HTTP ASGI app wrapped with Host guard, OAuth 2.1, static Bearer, and Upload UI."""
    streamable_http_path = "/" + streamable_http_path.strip().lstrip("/")
    if delivery:
        mcp_only = True
        if not oauth_provider or auth_token or disable_host_check or not is_loopback_host(host):
            raise ValueError("Chat delivery requires a Host-checked OAuth-only loopback listener.")
        if delivery.origin != oauth_provider.public_base_url:
            raise ValueError("OAuth and media delivery require the same HTTPS origin.")
        allowed_hosts = [urlsplit(delivery.origin).netloc]
    asgi_app = mcp.streamable_http_app(
        host=host,
        streamable_http_path=streamable_http_path,
        stateless_http=stateless_http,
        json_response=json_response,
        transport_security=_build_transport_security(
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
            disable_host_check=disable_host_check,
        ),
    )

    # Fail at startup if the SDK did not register the configured endpoint.
    routes = getattr(asgi_app, "routes", None)
    if isinstance(routes, (list, tuple)):
        paths = [getattr(route, "path", None) for route in routes]
        if streamable_http_path not in paths:
            raise RuntimeError(
                f"MCP SDK did not register the configured endpoint {streamable_http_path!r}. "
                f"Registered paths: {paths!r}. Check the installed MCP SDK version and --path."
            )

    return VideoHttpASGIApp(
        asgi_app,
        mcp_path=streamable_http_path,
        allowed_hosts=allowed_hosts,
        disable_host_check=disable_host_check,
        static_auth_token=auth_token,
        oauth_provider=oauth_provider,
        upload_manager=None if mcp_only else service.uploads,
        service=None if mcp_only else service,
        delivery=delivery,
    )


def _run_http_listeners(uvicorn, remote_app, local_app, *, host, port, local_port, log_config):
    from starlette.applications import Starlette

    local_address = ("127.0.0.1", local_port)

    @asynccontextmanager
    async def lifespan(_app):
        remote_sdk = remote_app.app
        local_sdk = local_app.app
        async with remote_sdk.router.lifespan_context(remote_sdk), local_sdk.router.lifespan_context(local_sdk):
            yield

    lifecycle = Starlette(lifespan=lifespan)

    async def dispatch(scope, receive, send):
        if scope["type"] == "lifespan":
            await lifecycle(scope, receive, send)
            return
        # Uvicorn supplies the accepted socket's local address here. Host and
        # forwarding headers cannot select the unauthenticated application.
        app = local_app if scope.get("server") == local_address else remote_app
        await app(scope, receive, send)

    config = uvicorn.Config(dispatch, host=host, port=port, log_config=log_config)
    remote_family = socket.AF_INET6 if ":" in host else socket.AF_INET
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as local_socket:
        if sys.platform == "win32":
            local_socket.setsockopt(socket.SOL_SOCKET, socket.SO_EXCLUSIVEADDRUSE, 1)
        local_socket.bind(local_address)
        with socket.create_server((host, port), family=remote_family) as remote_socket:
            if not remote_app.delivery:
                sys.stderr.write(f"Local MCP listening on http://127.0.0.1:{local_port}{local_app.mcp_path}\n")
            uvicorn.Server(config).run(sockets=[remote_socket, local_socket])


def run_mcp_server(
    mcp: Any,
    service: VideoMCPService,
    *,
    transport: str = "stdio",
    host: str = "127.0.0.1",
    port: int = 8000,
    streamable_http_path: str = "/mcp",
    stateless_http: bool = False,
    json_response: bool = False,
    allowed_hosts: list[str] | None = None,
    allowed_origins: list[str] | None = None,
    disable_host_check: bool = False,
    auth_token: str = "",
    oauth_provider: SingleUserOAuthProvider | None = None,
    local_http_port: int | None = None,
    delivery: NativeDelivery | None = None,
) -> None:
    """Run the official STDIO or wrapped Streamable HTTP transport."""
    if transport == "streamable-http":
        modes: list[str] = []
        if oauth_provider is not None:
            modes.append("OAuth 2.1")
        if auth_token.strip():
            modes.append("Static Bearer")
        auth_label = " + ".join(modes) if modes else "anonymous"
        if delivery:
            event("starting")
        else:
            sys.stderr.write(
                f"Starting vidinspect-mcp (mcp_v2, {auth_label}, Upload UI enabled) Streamable HTTP endpoint at "
                f"http://{host}:{port}{streamable_http_path}\n"
            )
        import uvicorn

        asgi_app = build_streamable_http_asgi_app(
            mcp,
            service,
            host=host,
            streamable_http_path=streamable_http_path,
            stateless_http=stateless_http,
            json_response=json_response,
            allowed_hosts=allowed_hosts,
            allowed_origins=allowed_origins,
            disable_host_check=disable_host_check,
            auth_token=auth_token,
            oauth_provider=oauth_provider,
            delivery=delivery,
        )
        uv_kwargs: dict[str, Any] = {
            "host": host,
            "port": port,
            "log_config": build_redacted_uvicorn_log_config(private=bool(delivery)),
        }
        if local_http_port is not None:
            local_security = {
                "allowed_hosts": ["127.0.0.1", "localhost"],
                "allowed_origins": [
                    f"http://127.0.0.1:{local_http_port}", f"http://localhost:{local_http_port}",
                ],
            }
            local_mcp = build_mcp_server(service, portal_available=asgi_app.uploads is not None)
            local_app = build_streamable_http_asgi_app(
                local_mcp,
                service,
                streamable_http_path=streamable_http_path,
                stateless_http=stateless_http,
                json_response=json_response,
                mcp_only=True,
                **local_security,
            )
            _run_http_listeners(uvicorn, asgi_app, local_app, local_port=local_http_port, **uv_kwargs)
            return
        uvicorn.run(asgi_app, **uv_kwargs)
        return

    mcp.run(transport="stdio")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="vidinspect-mcp: Full audio+visual video MCP server")
    parser.add_argument(
        "--transport",
        choices=["stdio", "streamable-http"],
        default="stdio",
        help="MCP transport mode (default: stdio for Codex / local clients; streamable-http for ChatGPT Web).",
    )
    parser.add_argument("--host", default="127.0.0.1", help="Bind host for streamable-http.")
    parser.add_argument("--port", type=int, default=8000, help="Bind port for streamable-http.")
    parser.add_argument(
        "--local-http-port", type=int,
        help="Also serve MCP without authentication on a separate 127.0.0.1 port.",
    )
    parser.add_argument(
        "--path",
        default="/mcp",
        help="HTTP endpoint path for streamable-http (default: /mcp).",
    )
    parser.add_argument(
        "--public-base-url",
        default="",
        help="Public HTTPS origin (e.g. https://video.example.com) used for OAuth metadata and upload links.",
    )
    parser.add_argument(
        "--allowed-host",
        action="append",
        default=[],
        help="Additional Host header allowlist entry for reverse-proxy / HTTPS domains (repeatable).",
    )
    parser.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        help="Additional Origin header allowlist entry for browser clients (repeatable).",
    )
    parser.add_argument(
        "--disable-host-check",
        action="store_true",
        help="Disable MCP SDK DNS-rebinding Host allowlist (use only behind a trusted reverse proxy/tunnel).",
    )
    parser.add_argument(
        "--oauth-passcode",
        "--oauth-password",
        dest="oauth_passcode",
        default="",
        help="Enable built-in single-user OAuth 2.1 for ChatGPT Web (or set VIDEO_MCP_OAUTH_PASSCODE).",
    )
    parser.add_argument(
        "--oauth-client-id",
        default="",
        help="Optional predefined OAuth client_id for ChatGPT Advanced OAuth Settings.",
    )
    parser.add_argument(
        "--oauth-client-cred",
        "--oauth-client-secret",
        dest="oauth_client_cred",
        default="",
        help="Optional predefined OAuth client credential paired with --oauth-client-id.",
    )
    parser.add_argument(
        "--oauth-client-redirect-uri", default="",
        help="Exact registered redirect URI for --oauth-client-id (or set VIDEO_MCP_OAUTH_CLIENT_REDIRECT_URI).",
    )
    parser.add_argument(
        "--auth-token",
        default="",
        help="Optional static Bearer token for gateway/API callers (or set VIDEO_MCP_AUTH_TOKEN).",
    )
    parser.add_argument(
        "--allow-anonymous",
        action="store_true",
        help="Explicitly allow unauthenticated Streamable HTTP when --allowed-host or non-loopback --host is used.",
    )
    parser.add_argument(
        "--allowed-media-dir",
        action="append",
        default=[],
        help="Whitelist a local directory for video inspection (repeatable; or set VIDEO_MCP_ALLOWED_MEDIA_DIRS).",
    )
    parser.add_argument(
        "--default-engine",
        choices=["auto", "gemini", "local"],
        default="",
        help="Default video engine when inspect_video(engine='default') is called (or set VIDEO_MCP_DEFAULT_ENGINE).",
    )
    parser.add_argument(
        "--media-resolution",
        choices=VALID_MEDIA_RESOLUTIONS,
        default="",
        help="Default media resolution for Gemini video tokens & contact sheets (or set VIDEO_MCP_MEDIA_RESOLUTION).",
    )
    parser.add_argument(
        "--thinking-level",
        choices=VALID_THINKING_LEVELS,
        default="",
        help="Default Gemini thinking strength (or set VIDEO_MCP_THINKING_LEVEL).",
    )
    parser.add_argument(
        "--disable-local-files",
        action="store_true",
        help="Disable all local file access (URL + private upload only).",
    )
    parser.add_argument(
        "--allow-unrestricted-local-files",
        action="store_true",
        help="Explicitly allow unrestricted local filesystem paths in streamable-http mode (NOT recommended).",
    )
    parser.add_argument(
        "--stateless-http",
        action="store_true",
        help="Run Streamable HTTP in stateless mode without server-side session tracking.",
    )
    parser.add_argument(
        "--json-response",
        action="store_true",
        help="Respond to Streamable HTTP POST requests with plain JSON instead of SSE streams.",
    )
    args = parser.parse_args(argv)
    args.path = "/" + args.path.strip().lstrip("/")

    if argv is None:
        use_project_settings()
    base_settings = Settings.from_env()
    auth_token = (args.auth_token or base_settings.http_auth_token).strip()
    oauth_passcode = (args.oauth_passcode or base_settings.oauth_passcode).strip()
    oauth_client_id = (args.oauth_client_id or base_settings.oauth_client_id).strip()
    oauth_client_cred = (args.oauth_client_cred or base_settings.oauth_client_cred).strip()
    oauth_client_redirect_uri = args.oauth_client_redirect_uri or base_settings.oauth_client_redirect_uri
    default_engine = args.default_engine or base_settings.default_engine
    media_resolution = args.media_resolution or base_settings.media_resolution
    thinking_level = args.thinking_level or base_settings.thinking_level

    allowed_hosts = list(args.allowed_host)
    explicit_public_url = (args.public_base_url or base_settings.public_base_url).strip().rstrip("/")
    mode = "off"
    if args.transport == "streamable-http":
        mode = os.environ.get("VIDEO_MCP_CHATGPT_DELIVERY", "off").strip()
        if mode not in {"off", "explicit", "default"}:
            parser.error("VIDEO_MCP_CHATGPT_DELIVERY must be off, explicit or default.")
        if mode != "off":
            try:
                explicit_public_url = https_origin(explicit_public_url)
            except ValueError as exc:
                parser.error(str(exc))
            if (not is_loopback_host(args.host) or not oauth_passcode or args.allow_anonymous
                    or auth_token or args.disable_host_check):
                parser.error("Chat delivery requires loopback, Host checks and OAuth only.")
            if args.allow_unrestricted_local_files or args.allowed_media_dir:
                parser.error("Chat delivery cannot serve local paths.")
            args.disable_local_files = True
    if explicit_public_url:
        pub_host = urlsplit(explicit_public_url).netloc
        if pub_host and pub_host not in allowed_hosts:
            allowed_hosts.append(pub_host)

    public_base_url = _derive_public_base_url(
        explicit_public_url,
        allowed_hosts=allowed_hosts,
        host=args.host,
        port=args.port,
    )

    cli_media_dirs = parse_dir_list(args.allowed_media_dir)
    combined_dirs: list[Any] = list(base_settings.allowed_media_dirs)
    for d in cli_media_dirs:
        if d not in combined_dirs:
            combined_dirs.append(d)
    allowed_media_dirs = tuple(combined_dirs)

    # Enforce safe-by-default authentication when exposing Streamable HTTP beyond localhost.
    is_public_http = args.transport == "streamable-http" and (
        bool(allowed_hosts) or not is_loopback_host(args.host)
    )
    has_http_auth = bool(oauth_passcode) or bool(auth_token)
    if args.local_http_port is not None:
        if args.transport != "streamable-http" or not has_http_auth:
            parser.error("--local-http-port requires an authenticated Streamable HTTP primary listener.")
        if not 1 <= args.local_http_port <= 65535 or args.local_http_port == args.port:
            parser.error("--local-http-port must be a valid TCP port distinct from --port.")
    if is_public_http and not has_http_auth and not args.allow_anonymous:
        sys.stderr.write(
            "Error: Refusing to expose Streamable HTTP on a public host/domain without authentication.\n"
            "For ChatGPT Web OAuth, pass --oauth-passcode <passcode> (or set VIDEO_MCP_OAUTH_PASSCODE).\n"
            "For gateway/API Bearer auth, pass --auth-token <token> (or set VIDEO_MCP_AUTH_TOKEN).\n"
            "(Pass --allow-anonymous only if an upstream reverse proxy / gateway enforces authentication.)\n"
        )
        return 2

    # Enforce safe-by-default local-file sandboxing in Streamable HTTP mode.
    if args.disable_local_files:
        allow_local_files = False
    elif args.transport == "streamable-http":
        if allowed_media_dirs:
            allow_local_files = True
        elif args.allow_unrestricted_local_files:
            allow_local_files = True
            sys.stderr.write(
                "Warning: Streamable HTTP running with UNRESTRICTED local file access (--allow-unrestricted-local-files).\n"
            )
        else:
            allow_local_files = False
            sys.stderr.write(
                "Security: Streamable HTTP defaults to URL + private upload:<id> only (arbitrary local paths disabled). "
                "Pass --allowed-media-dir <dir> to expose specific local folders.\n"
            )
    else:
        allow_local_files = base_settings.allow_local_files

    expose_host_paths = args.transport != "streamable-http"

    settings = base_settings.with_security_overrides(
        allow_local_files=allow_local_files,
        allowed_media_dirs=allowed_media_dirs,
        http_auth_token=auth_token,
        public_base_url=public_base_url,
        oauth_passcode=oauth_passcode,
        oauth_client_id=oauth_client_id,
        oauth_client_cred=oauth_client_cred,
        oauth_client_redirect_uri=oauth_client_redirect_uri,
        expose_host_paths=expose_host_paths,
        default_engine=default_engine,
        media_resolution=media_resolution,
        thinking_level=thinking_level,
    )
    if mode != "off":
        settings = replace(settings, public_bv_cache=True)
    service = VideoMCPService(settings=settings)
    delivery = NativeDelivery(service, mode) if mode != "off" else None

    oauth_provider: SingleUserOAuthProvider | None = None
    if args.transport == "streamable-http" and oauth_passcode:
        try:
            oauth_provider = SingleUserOAuthProvider(
                public_base_url=public_base_url,
                mcp_path=args.path,
                admin_passphrase=oauth_passcode,
                state_path=settings.cache_dir / "oauth_state.json",
                static_client_id=oauth_client_id,
                static_client_cred=oauth_client_cred,
                static_redirect_uri=oauth_client_redirect_uri,
            )
        except ValueError as exc:
            parser.error(str(exc))

    try:
        mcp = build_mcp_server(service, delivery=delivery) if delivery else build_mcp_server(service)
    except ImportError:
        sys.stderr.write(
            f'Error: {args.transport} requires MCP SDK 2.x (pip install "mcp>=2.3.0,<3").\n'
        )
        return 1

    run_mcp_server(
        mcp,
        service,
        transport=args.transport,
        host=args.host,
        port=args.port,
        streamable_http_path=args.path,
        stateless_http=args.stateless_http,
        json_response=args.json_response,
        allowed_hosts=allowed_hosts,
        allowed_origins=args.allowed_origin,
        disable_host_check=args.disable_host_check,
        auth_token=auth_token,
        oauth_provider=oauth_provider,
        local_http_port=args.local_http_port,
        delivery=delivery,
    )
    if delivery:
        event("stopped")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

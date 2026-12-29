"""Safe timing events and tool errors. Raw exception text may contain credentials."""
from contextlib import contextmanager
from contextvars import ContextVar
from functools import wraps
import json
import logging
import re
import sys
from hashlib import sha256
from time import monotonic
from urllib.parse import urlsplit

from .gemini_diagnostics import GeminiRequestError, diagnostic_id, redact_error

_current = ContextVar("video_tool_trace", default=None)
_observer = ContextVar("video_stage_observer", default=None)
_log = logging.getLogger(__name__)


def failure_stage(exc):
    if isinstance(exc, GeminiRequestError):
        return exc.diagnostic.stage
    name = getattr(exc, "video_stage", None)
    return name if isinstance(name, str) and re.fullmatch(r"[a-z][a-z_]{0,127}", name) else "tool_execution"


def failure_id(exc):
    if isinstance(exc, GeminiRequestError):
        return exc.diagnostic.diagnostic_id
    value = getattr(exc, "video_diagnostic_id", None)
    if not isinstance(value, str) or not re.fullmatch("[0-9a-f]{32}", value):
        value = exc.video_diagnostic_id = diagnostic_id()
    return value


class DeliveryError(RuntimeError):
    video_stage = "media_delivery"


class OperationInProgress(RuntimeError):
    pass


class RefreshIntentConflict(OperationInProgress):
    def __init__(self, task_id, active_refresh):
        self.task_id = task_id
        mode = "force-refresh" if active_refresh else "standard analysis"
        super().__init__(f"A {mode} task is already queued or running for this analysis. The new request was not submitted.")


class FreeOverrideAuthorizationRequired(RuntimeError):
    video_stage = "model_selection"


class ZoomCountError(ValueError):
    pass


class WindowPlanError(ValueError):
    def __init__(self, code, message, **context):
        super().__init__(message)
        self.code = code
        self.context = context


def traced(fn):
    @wraps(fn)
    def wrapped(*args, **kwargs):
        trace = {"tool": fn.__name__, "stages_sec": {}}
        state = _observer.get()
        if state is not None:
            trace["task_id"] = state[0]
        token = _current.set(trace)
        began = monotonic()
        try:
            result = fn(*args, **kwargs)
            if isinstance(result, dict) and result.get("status") == "failed" and result.get("error"):
                failure = result["error"]
                trace.update(outcome="error", diagnostic_id=failure["diagnostic_id"], failed_stage=failure["stage"])
            else:
                trace["outcome"] = "ok"
            return result
        except Exception as exc:
            trace["outcome"] = "error"
            trace["diagnostic_id"] = failure_id(exc)
            trace["failed_stage"] = failure_stage(exc)
            if isinstance(exc, WindowPlanError):
                trace.update(exc.context)
            raise
        finally:
            if "diagnostic_id" not in trace:
                trace["diagnostic_id"] = diagnostic_id()
            trace["elapsed_sec"] = round(monotonic() - began, 3)
            _current.reset(token)
            try:
                print("VIDEO_TIMING " + json.dumps(trace, separators=(",", ":")), file=sys.stderr, flush=True)
            except (OSError, ValueError):
                pass
    return wrapped


@contextmanager
def observe_stages(task_id, report):
    token = _observer.set((task_id, report))
    try:
        yield
    finally:
        _observer.reset(token)


@contextmanager
def stage(name):
    began = monotonic()
    observer = _observer.get()
    if observer is not None:
        previous = observer[1]((name, began))
    try:
        yield
    except Exception as exc:
        if not hasattr(exc, "video_stage"):
            exc.video_stage = name
        raise
    finally:
        if observer is not None:
            observer[1](previous)
        trace = _current.get()
        if trace is not None:
            times = trace["stages_sec"]
            times[name] = round(times.get(name, 0) + monotonic() - began, 4)


def identify_analysis(cache_key):
    trace = _current.get()
    if trace is not None:
        trace["cache_key"] = cache_key


def log_media_failure(exc, source, process=None, phase="media_download"):
    """Emit local download evidence under the same ID as the tool error."""
    from .security import redact_host_paths

    if isinstance(exc, OperationInProgress):
        return
    if not hasattr(exc, "video_stage"):
        exc.video_stage = phase

    def clean(value):
        value = re.sub(r"\x1b\[[0-?]*[ -/]*[@-~]", "", str(value or ""))
        value = re.sub(r"https?://[^\s\"'<>]+", "<url>", value, flags=re.I)
        value = re.sub(r"(?im)\b(?:authorization|proxy-authorization|cookie|set-cookie)\s*[:=][^\r\n]*",
                       "<credential-header>", value)
        value = re.sub(
            r"""(?ix)(--(?:cookies?|username|password|token|api-key)(?:=|\s+)
                   |\b(?:passwd|secret|session(?:id)?)["']?\s*[:=]\s*)
                   (?:"[^"\r\n]*"|'[^'\r\n]*'|[^\s,;&]+)""",
            r"\1<credential>", value,
        )
        return redact_host_paths(redact_error(value))

    try:
        host = (urlsplit(source).hostname or "").lower()
        if not re.fullmatch(r"[a-z0-9.-]{1,253}", host):
            host = "unknown"
        stderr = clean(process.stderr) if process is not None and process.stderr is not None else None
        statuses = {int(match) for match in re.findall(
            r"(?i)\bHTTP(?: Error|/\d(?:\.\d+)?)?(?:[ \t]+|:[ \t]*)([1-5]\d{2})\b", stderr or ""
        )}
        if re.search(r"(?i)\b403 Forbidden\b", stderr or ""):
            statuses.add(403)
        row = {
            "diagnostic_id": failure_id(exc),
            "stage": failure_stage(exc),
            "source_url": redact_error(source),
            "source_host": host,
            "source_sha256": sha256(source.encode("utf-8")).hexdigest(),
            "exception_class": type(exc).__name__,
            "exception_message": clean(exc)[:16000],
            "ytdlp_exit_code": process.returncode if process is not None else None,
            "ytdlp_stderr": stderr[:16000] if stderr is not None else None,
            "reported_http_statuses": sorted(statuses),
        }
        exc.media_reason = stderr or row["exception_message"]
        row["error_code"] = json.loads(tool_error(exc, source))["error_code"]
        print("VIDEO_MEDIA_DIAGNOSTIC " + json.dumps(row, ensure_ascii=True, separators=(",", ":")),
              file=sys.stderr, flush=True)
    except (OSError, ValueError):
        pass


def outbound_hint(exc, *, chinese=False):
    """Display guidance from existing errors only. Never include a target or proxy URL."""
    import socket
    from .security import OutboundTargetDenied

    def hint(en, zh):
        return zh if chinese else en

    if isinstance(exc, OutboundTargetDenied):
        if "resolved to a blocked private/internal IP" in str(exc):
            return hint("DNS returned a restricted address. Check local DNS for Fake-IP answers or use a local file.",
                        "域名解析结果含受限地址。请检查本机 DNS 是否返回 Fake-IP，或改用本地视频。")
        return hint("The video address is restricted. Use a public link or an authorized local file.",
                    "视频地址受限。请使用公网视频链接或有权访问的本地文件。")
    if isinstance(exc, PermissionError):
        text = str(exc)
        if text.startswith(("Unsupported upstream proxy scheme", "Upstream proxy URL must", "Upstream proxy points")):
            return hint("Check VIDEO_MCP_UPSTREAM_PROXY. Use an HTTP or HTTPS proxy with a valid host and port.",
                        "请检查 VIDEO_MCP_UPSTREAM_PROXY 的地址和端口。仅支持 HTTP 或 HTTPS 上游代理。")
        if text.startswith("Failed to resolve outbound host") or (
            text.startswith("Outbound host ") and text.endswith("did not resolve to any permitted public IP.")
        ):
            return hint("Local DNS must resolve the video host to public addresses even with an upstream proxy.",
                        "本机 DNS 未能解析出可用的公网地址。即使配置了上游代理，也需要本机解析视频域名。")
        if text.startswith("yt-dlp ") and text.endswith("blocked by SSRF egress guard."):
            return hint("A media request failed the outbound check. Check redirects, local DNS and proxy settings.",
                        "媒体请求未通过出站检查。请检查跳转目标、本机 DNS 和上游代理设置。")
    if failure_stage(exc) not in {"source_validation", "redirect_validation"}:
        return ""
    cause = exc.__cause__
    if isinstance(cause, OSError) and str(cause).startswith("Upstream proxy CONNECT "):
        return hint("The upstream proxy did not establish a tunnel. Check proxy access and CONNECT to public IPs.",
                    "上游代理未能建立隧道。请检查代理权限及是否支持向公网 IP 发起 CONNECT。")
    if isinstance(cause, socket.gaierror):
        return hint("DNS lookup failed. Check resolution of the video host and any configured proxy on the server.",
                    "域名解析失败。请在服务所在电脑检查视频域名和代理主机名能否解析。")
    if (isinstance(cause, OSError) and isinstance(exc, PermissionError)
            and str(exc).startswith("Outbound URL redirect validation failed")):
        return hint("Check the public URL and network. If using a proxy, check VIDEO_MCP_UPSTREAM_PROXY and NO_PROXY.",
                    "视频链接检查失败。请确认公网链接和网络可用。使用代理时检查 VIDEO_MCP_UPSTREAM_PROXY 和 NO_PROXY。")
    return ""


def tool_error(exc, source=None):
    from .adaptive import SamplingError
    from .analysis_preferences import PreferencesError
    from .gemini_files import FileProcessingFailed, FileProcessingTimeout
    from .gemini_profiles import ModelOverrideAuthorizationRequired, PaidAuthorizationRequired, ProfileError
    from .processes import MediaCommandTimeout
    from .security import OutboundTargetDenied
    from .url_fetcher import (MediaAccessContextRequired, MediaCacheAccessDenied, MediaHTTPForbidden,
                              MediaQualificationError, MissingAudioTrack)

    location = failure_stage(exc)
    event_id = failure_id(exc)
    code, message = "TOOL_FAILED", str(exc) or type(exc).__name__
    action = "Check the server log using the diagnostic ID."
    retryable = False
    file_error = exc.__cause__ if isinstance(exc, GeminiRequestError) and location == "files_poll" else exc
    if isinstance(file_error, FileProcessingTimeout):
        location = "files_poll"
        code = "GEMINI_FILE_PROCESSING_TIMEOUT"
        message = "Gemini Files API did not finish processing the video before the deadline."
        action = "Check the usage ledger before manually resubmitting the analysis."
    elif isinstance(file_error, FileProcessingFailed):
        location = "files_poll"
        code = "GEMINI_FILE_PROCESSING_FAILED"
        message = "Gemini Files API reported FAILED while processing the video."
        action = "Check that the video is readable and encoded in a supported format before resubmitting."
    elif isinstance(exc, GeminiRequestError):
        diag = exc.diagnostic
        code = diag.google_status or ("GEMINI_HTTP_" + str(diag.http_status) if diag.http_status else "GEMINI_REQUEST_FAILED")
        message = str(exc)
        action = "Check the usage ledger before resubmitting the analysis."
    elif isinstance(exc, FreeOverrideAuthorizationRequired):
        code = "FREE_OVERRIDE_AUTHORIZATION_REQUIRED"
        action = ("请用户选择 Paid（可能收费）、Free 或本地分析。不要自动切换。"
                  "仅在用户明确选择 Free 后，才传 api_profile='free' 和 free_override_authorized=true。")
    elif isinstance(exc, PaidAuthorizationRequired):
        code, message = "PAID_AUTHORIZATION_REQUIRED", str(exc)
        action = "Explain the cost impact, get separate Paid approval, then pass api_profile='paid' and paid_authorized=true."
    elif isinstance(exc, ModelOverrideAuthorizationRequired):
        code, message = "MODEL_OVERRIDE_AUTHORIZATION_REQUIRED", str(exc)
        action = "Get approval for the concrete model and set model_override_authorized=true, or omit the model override."
    elif isinstance(exc, PreferencesError):
        from .security import redact_host_paths
        code, message = "GEMINI_PROFILE_ERROR", redact_host_paths(str(exc))
    elif isinstance(exc, ProfileError):
        code, message = "GEMINI_PROFILE_ERROR", str(exc)
        action = "Check the selected Free or Paid Profile and model settings using the diagnostic ID."
    elif isinstance(exc, MediaCacheAccessDenied) and exc.busy:
        code, message = "MEDIA_CACHE_ACCESS_DENIED", "The cached video is in use."
        action = ("Close applications holding this file and try again manually. "
                  "Do not change permissions, retry automatically or switch API profiles.")
    elif isinstance(exc, MediaCacheAccessDenied):
        code, message = "MEDIA_CACHE_ACCESS_DENIED", "The service cannot read or save the cached video."
        action = ("Check the service account and permissions for this video. Keep the original file. "
                  "Do not retry automatically or switch API profiles.")
    elif isinstance(exc, MediaCommandTimeout):
        code, message = "MEDIA_COMMAND_TIMEOUT", str(exc)
        action = "Check the media and local process logs before retrying."
    elif isinstance(exc, RefreshIntentConflict):
        code = "REQUEST_IN_PROGRESS"
        action = ("Query the active task using task_id. When it finishes, resubmit with the original "
                  "force_refresh value only if the analysis is still needed.")
        retryable = True
    elif isinstance(exc, OperationInProgress):
        code, message = "REQUEST_IN_PROGRESS", "Another request is working on the same cached resource."
        action, retryable = "Wait for completion and retry without force_refresh.", True
    elif location in {"redirect_validation", "source_validation"} and isinstance(exc.__cause__, OSError):
        code, message = "URL_PROBE_FAILED", "The server could not complete the outbound URL check."
        action, retryable = "Check network reachability and try the original public link again.", True
    elif isinstance(exc, OutboundTargetDenied):
        code, message = "OUTBOUND_TARGET_DENIED", "The outbound address failed the public-network access policy."
        action = "Check that the original public link resolves to a permitted public address."
    elif isinstance(exc, PermissionError) and getattr(exc, "winerror", None) == 5:
        code, message = "OS_ACCESS_DENIED", "Windows denied access during " + location + "."
        action = "Check the service account access to the media executable or working directory."
    elif isinstance(exc, PermissionError):
        code, message = "ACCESS_DENIED", "The operation was denied during " + location + "."
        action = "Check the source URL or the configured access policy."
    elif isinstance(exc, MediaAccessContextRequired):
        code, message = "MEDIA_ACCESS_CONTEXT_REQUIRED", "The platform extractor reported that fresh cookies are required."
        action = "Check whether the original link is available with the configured access."
    elif isinstance(exc, MediaHTTPForbidden):
        code, message = "MEDIA_HTTP_403", "The media extractor reported HTTP 403 Forbidden."
        action = "Verify that the source permits access to the original link."
    elif isinstance(exc, MissingAudioTrack):
        code, message = "MEDIA_DELIVERY_FAILED", str(exc)
        action = ("Generation did not start for this submission. Check saved windows and usage first. "
                  "Retry the source or prepare the plan again when audio or silence can be confirmed. "
                  "Do not replay a Paid request automatically.")
    elif isinstance(exc, MediaQualificationError) or location == "media_delivery":
        code = "MEDIA_DELIVERY_FAILED"
        message = str(exc) if isinstance(exc, DeliveryError) else "Could not prepare the file for delivery."
        action = "Check media compatibility and availability. Do not switch engines automatically."
    elif location in {"media_download", "metadata_fetch"}:
        code, message = "MEDIA_FETCH_FAILED", "Media retrieval failed during " + location + "."
        action = "Verify the original link and its availability to the configured downloader."
    elif isinstance(exc, FileNotFoundError):
        code, message = "RESOURCE_NOT_FOUND", "A required file or executable was unavailable."
    elif isinstance(exc, WindowPlanError):
        code, message = exc.code, str(exc)
        action = "Use the saved analysis plan and its segment index."
    elif isinstance(exc, ZoomCountError):
        code, message = "INVALID_ARGUMENT", str(exc)
        action = "Use a count within the limit for the selected image layout."
    elif location == "media_processing" and isinstance(exc, SamplingError):
        code, message = "MEDIA_PROCESSING_FAILED", "FFmpeg could not prepare the video segment."
        action = "Check FFmpeg, the source video and available disk space before trying again."
    elif location == "frame_sampling" and isinstance(exc, SamplingError):
        code, message = "FRAME_SAMPLING_FAILED", "FFmpeg could not sample the video."
        action = "Check that the input is readable and FFmpeg can decode the selected interval."
    elif isinstance(exc, ValueError):
        code, message = "INVALID_ARGUMENT", str(exc)
        action = "Check the source, time range and analysis parameters."
    elif location == "frame_extraction":
        code, message = "FRAME_EXTRACTION_FAILED", "The decoder could not extract the requested frames."
        action = "Check that the selected interval contains decodable frames."
    if code in {"OUTBOUND_TARGET_DENIED", "URL_PROBE_FAILED", "ACCESS_DENIED"}:
        action = outbound_hint(exc) or action
    result = dict(error_code=code, stage=location, message=redact_error(message), retryable=retryable,
                  diagnostic_id=event_id, suggested_action=action)
    if isinstance(exc, GeminiRequestError):
        result["exception_class"] = exc.diagnostic.exception_class
        if exc.diagnostic.provider_max_fps is not None:
            result["provider_max_fps"] = exc.diagnostic.provider_max_fps
    if reason := getattr(exc, "media_reason", None):
        result.update(exception_class=type(exc).__name__, upstream_reason=reason)
    if isinstance(exc, WindowPlanError):
        result.update(exc.context)
    if isinstance(exc, RefreshIntentConflict):
        result["task_id"] = exc.task_id
    if not isinstance(exc, GeminiRequestError):
        _log.debug("Video diagnostic %s: %s", event_id, result["message"])
    return json.dumps(result, ensure_ascii=False)

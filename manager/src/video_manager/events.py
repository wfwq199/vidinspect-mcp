"""Small, bounded logs containing only explicit diagnostics and safe fields."""

from __future__ import annotations

import json
import math
import re
from datetime import datetime
from pathlib import Path

MAX_LOG_BYTES = 1_000_000
HTTP_EVENT = re.compile(r'"(GET|POST|DELETE|OPTIONS|HEAD) [^"]+ HTTP/[\d.]+" (\d{3})')


DIAGNOSTIC_PREFIX = "GEMINI_DIAGNOSTIC "
CACHE_PREFIX = "VIDEO_CACHE_DIAGNOSTIC "
CACHE_OPERATIONS = {
    "access": "访问", "account": "账户检查", "staging": "暂存", "open_staged": "打开暂存文件",
    "set_permissions": "设置权限", "unsafe_file": "文件安全检查", "read": "读取",
    "rename": "重命名", "cleanup": "清理", "rollback": "回滚",
}
STAGES = frozenset("""
client_init files_upload files_poll files_delete client_close generate_content usage_ledger
source_validation redirect_validation metadata_fetch media_download media_probe model_selection
frame_extraction report_save report_render timestamp_validation timeline_validation tool_execution
cache_identity cache_lookup media_cache segment_plan media_processing input_validation frame_sampling media_delivery
""".split())
GOOGLE_STATUSES = frozenset("""
CANCELLED UNKNOWN INVALID_ARGUMENT DEADLINE_EXCEEDED NOT_FOUND ALREADY_EXISTS PERMISSION_DENIED
RESOURCE_EXHAUSTED FAILED_PRECONDITION ABORTED OUT_OF_RANGE UNIMPLEMENTED INTERNAL UNAVAILABLE
DATA_LOSS UNAUTHENTICATED OK
""".split())
SENSITIVE_IDENTIFIER = re.compile(r"AIza[A-Za-z0-9_-]{20,}|AQ\.[A-Za-z0-9_-]{20,}", re.IGNORECASE)


def event_dir(data_dir: Path) -> Path:
    return data_dir / "logs"


def emit(data_dir: Path, component: str, message: str, *, diagnostic: dict | None = None) -> None:
    directory = event_dir(data_dir)
    active = directory / f"{component}.log"
    record = {"time": datetime.now().astimezone().isoformat(timespec="seconds"), "event": message}
    if diagnostic is not None:
        record["diagnostic"] = diagnostic
    try:
        directory.mkdir(parents=True, exist_ok=True)
        try:
            if active.stat().st_size > MAX_LOG_BYTES:
                active.replace(directory / f"{component}.previous.log")
        except OSError:
            # Windows readers can temporarily prevent renaming the active file.
            pass
        with active.open("a", encoding="utf-8", errors="replace") as stream:
            stream.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError:
        # Logging cannot control the lifetime of the monitored service.
        pass


def diagnostic_summary(record: dict) -> str:
    http = record["http_status"]
    status = f" · HTTP {http}" if http is not None else ""
    profile = record["profile"] or "未知 Profile"
    model = record["model"] or "未知模型"
    fields = [f"Gemini 请求错误 · {record['stage']} · {profile} / {model}",
              f"{record['exception_class']}{status}", record.get("google_status"), record["diagnostic_id"]]
    if limit := record.get("provider_max_fps"):
        fields.append(f"FPS 上限 {limit:g}")
    fields.append(record.get("provider_message"))
    return " · ".join(filter(None, fields))


def nonnegative(value):
    return type(value) in (int, float) and 0 <= value < math.inf


def diagnostic_fields(row):
    if not re.fullmatch(r"[0-9a-f]{32}", row["diagnostic_id"]) or row["stage"] not in STAGES:
        raise ValueError("Invalid diagnostic ID or stage.")
    name = row["exception_class"]
    if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", name) or SENSITIVE_IDENTIFIER.search(name):
        raise ValueError("Invalid exception class.")
    return {key: row[key] for key in ("diagnostic_id", "stage", "exception_class")}


def child_diagnostic(component: str, line: str) -> dict | None:
    """Accept only the explicitly supported fields of a diagnostic event."""
    if component != "mcp" or not line.startswith(DIAGNOSTIC_PREFIX):
        return None
    try:
        raw = json.loads(line[len(DIAGNOSTIC_PREFIX):])
        payload = diagnostic_fields(raw)
        for key, allowed in (("profile", ("free", "paid")), ("google_status", GOOGLE_STATUSES)):
            value = raw.get(key)
            payload[key] = value if isinstance(value, str) and value in allowed else None
        for key in ("model", "request_id", "retry_after", "occurred_at"):
            value = raw.get(key)
            payload[key] = value if (isinstance(value, str) and re.fullmatch(r"[A-Za-z0-9_./:+, -]{1,128}", value)
                                     and "://" not in value and not SENSITIVE_IDENTIFIER.search(value)) else None
        http = raw.get("http_status")
        payload["http_status"] = http if type(http) is int and 100 <= http <= 599 else None
        for key in ("attempt", "elapsed", "provider_max_fps"):
            value = raw.get(key)
            if nonnegative(value):
                payload[key] = value
        reason = raw.get("provider_message")
        if isinstance(reason, str) and reason and not SENSITIVE_IDENTIFIER.search(reason):
            payload["provider_message"] = reason
        return payload
    except (ValueError, TypeError, KeyError, OverflowError, RecursionError):
        return None


def timing_event(line):
    """Format allowlisted numbers and identifiers. Child stdout may also contain third-party text."""
    try:
        if len(line) > 4096:
            return None
        row = json.loads(line[len("VIDEO_TIMING "):])
        tool, outcome, event_id = row["tool"], row["outcome"], row["diagnostic_id"]
        if tool not in ("inspect_video", "zoom_in_frames", "read_timeline_chunk", "probe_video", "get_video_analysis_progress") or outcome not in ("ok", "error"):
            return None
        if not re.fullmatch(r"[0-9a-f]{32}", event_id):
            return None
        elapsed = row["elapsed_sec"]
        if not nonnegative(elapsed):
            return None
        times = row["stages_sec"]
        if not isinstance(times, dict):
            return None
        fields = [f"{key}={value:.4f}" for key, value in times.items() if key in STAGES
                  and nonnegative(value)]
        if isinstance(row.get("failed_stage"), str) and row["failed_stage"] in STAGES:
            fields.append("failed_stage=" + row["failed_stage"])
        if re.fullmatch(r"[0-9a-f]{20}(?:-w[1-9][0-9]*)?", str(row.get("cache_key", ""))):
            fields.append(f"cache_key={row['cache_key']}")
        if re.fullmatch(r"[0-9a-f]{32}", str(row.get("task_id", ""))):
            fields.append(f"task_id={row['task_id']}")
        for field in ("analysis_key", "recomputed_key"):
            if re.fullmatch(r"[0-9a-f]{20}", str(row.get(field, ""))):
                fields.append(f"{field}={row[field]}")
        if type(row.get("segment_index")) is int and row["segment_index"] > 0:
            fields.append(f"segment_index={row['segment_index']}")
        return f"{tool} {outcome} {event_id} elapsed={elapsed:.4f} " + " ".join(fields)
    except (TypeError, ValueError, OverflowError, KeyError, RecursionError):
        return None


def cache_fields(line):
    """Only cache operation names, native error codes and correlation IDs may reach the log."""
    if len(line) > 4096:
        return None
    try:
        row = json.loads(line[len(CACHE_PREFIX):])
        reason, event_id = row["reason"], row["diagnostic_id"]
        if row["stage"] != "media_cache" or reason not in CACHE_OPERATIONS:
            return None
        if event_id is None:
            if reason not in ("cleanup", "rollback"):
                return None
        elif not re.fullmatch(r"[0-9a-f]{32}", event_id):
            return None
        fields = dict(stage="media_cache", reason=reason, diagnostic_id=event_id)
        for key in ("winerror", "errno"):
            value = row.get(key)
            if value is not None and not (type(value) is int and 0 <= value <= 0xffffffff):
                return None
            fields[key] = value
        return fields
    except (ValueError, TypeError, KeyError, RecursionError):
        return None


def cache_summary(fields):
    parts = [f"视频缓存{CACHE_OPERATIONS[fields['reason']]}失败"]
    code = fields["winerror"]
    if code in (32, 33):
        parts.append("文件被占用")
    elif code == 5 or (code is None and fields["errno"] == 13):
        parts.append("权限不足")
    if code is not None:
        parts.append(f"WinError {code}")
    elif fields["errno"] is not None:
        parts.append(f"errno {fields['errno']}")
    if fields["diagnostic_id"]:
        parts.append(fields["diagnostic_id"])
    return " · ".join(parts)


DELIVERY_PREFIX = "VIDEO_DELIVERY "
DELIVERY_STAGES = frozenset("""
starting stopped transport_error transport_warning tool report_request media_request media_ready issued
request written interrupted failed range unissued missing
""".split())


def delivery_event(line):
    """Keep only the fixed vocabulary, correlation IDs and transfer counters."""
    if len(line) > 4096:
        return None
    try:
        row = json.loads(line[len(DELIVERY_PREFIX):])
        if not isinstance(row, dict) or row.get("stage") not in DELIVERY_STAGES:
            return None
        fields = {"stage": row["stage"]}
        for key, allowed in (
            ("engine", ("chatgpt", "local", "gemini")),
            ("tool", ("inspect_video", "probe_video", "zoom_in_frames", "read_timeline_chunk", "get_video_analysis_progress")),
            ("method", ("GET", "HEAD")),
            ("error_code", ("MEDIA_DELIVERY_FAILED", "MEDIA_HTTP_403", "MEDIA_CACHE_ACCESS_DENIED",
                            "MEDIA_FETCH_FAILED", "REQUEST_IN_PROGRESS", "INVALID_ARGUMENT",
                            "PAID_AUTHORIZATION_REQUIRED", "FREE_OVERRIDE_AUTHORIZATION_REQUIRED",
                            "MODEL_OVERRIDE_AUTHORIZATION_REQUIRED", "GEMINI_PROFILE_ERROR",
                            "ACCESS_DENIED", "OS_ACCESS_DENIED", "OUTBOUND_TARGET_DENIED",
                            "PLAN_PARAMETER_MISMATCH", "PLAN_NOT_FOUND", "PROFILE_POLICY_DENIED",
                            "SEGMENT_INDEX_INVALID", "ANALYSIS_MODE_MISMATCH", "FORCE_REFRESH_NOT_ALLOWED",
                            "MEDIA_ACCESS_CONTEXT_REQUIRED", "URL_PROBE_FAILED", "MEDIA_COMMAND_TIMEOUT",
                            "TOOL_FAILED")),
        ):
            if row.get(key) in allowed:
                fields[key] = row[key]
        for key, size in (("diagnostic_id", 32), ("reference", 16)):
            value = row.get(key)
            if isinstance(value, str) and re.fullmatch(rf"[0-9a-f]{{{size}}}", value):
                fields[key] = value
        for key in ("status", "bytes", "elapsed_sec"):
            if nonnegative(row.get(key)):
                fields[key] = row[key]
        for key in ("cache_hit", "explicit_engine"):
            if type(row.get(key)) is bool:
                fields[key] = row[key]
        return DELIVERY_PREFIX + json.dumps(fields, separators=(",", ":"))
    except (ValueError, TypeError, RecursionError):
        return None


def child_event(component: str, line: str) -> str | None:
    """Understand common events without copying raw lines, HTTP URLs or error bodies."""
    if component == "mcp" and line.startswith(DELIVERY_PREFIX):
        return delivery_event(line)
    if component == "mcp" and line.startswith(CACHE_PREFIX):
        fields = cache_fields(line)
        return CACHE_PREFIX + json.dumps(fields, separators=(",", ":")) if fields else None
    if component == "mcp" and line.startswith("VIDEO_MEDIA_DIAGNOSTIC "):
        try:
            if len(line) > 500000:
                return None
            row = json.loads(line[len("VIDEO_MEDIA_DIAGNOSTIC "):])
            details = ("source_url", "source_host", "source_sha256", "error_code", "exception_message", "ytdlp_stderr")
            row = diagnostic_fields(row) | {
                k: row[k] for k in details if isinstance(row.get(k), str) and not SENSITIVE_IDENTIFIER.search(row[k])
            } | {
                "ytdlp_exit_code": row.get("ytdlp_exit_code") if type(row.get("ytdlp_exit_code")) is int else None,
                "reported_http_statuses": [n for n in row["reported_http_statuses"] if type(n) is int and 100 <= n <= 599]
                                          if isinstance(row.get("reported_http_statuses"), list) else [],
            }
            return "VIDEO_MEDIA_DIAGNOSTIC " + json.dumps(row, ensure_ascii=False, separators=(",", ":"))
        except (ValueError, TypeError, KeyError, RecursionError):
            return None
    if component == "mcp" and line.startswith("VIDEO_TIMING "):
        return timing_event(line)
    text = line.casefold()
    if component == "mcp":
        if match := HTTP_EVENT.search(line):
            return f"HTTP {match[1]} {match[2]}"
        known = {
            "application startup complete": "MCP 应用启动完成",
            "address already in use": "MCP 端口已占用",
            "winerror 10048": "MCP 端口已占用",
            "refusing to expose": "MCP 启动拒绝公开未认证端点",
            "modulenotfounderror": "MCP 缺少 Python 模块",
            "application shutdown complete": "MCP 应用已关闭",
        }
    else:
        known = {
            "registered tunnel connection": "Cloudflare 已连接边缘节点",
            "retrying connection": "Cloudflare 正在重连",
            "failed to serve tunnel connection": "Cloudflare 边缘连接失败",
            "unauthorized": "Cloudflare 隧道认证失败",
            "cannot determine default origin certificate": "Cloudflare 找不到隧道凭据",
            "metrics server": "Cloudflare metrics 事件",
            "no connections remaining": "Cloudflare 当前无可用连接",
        }
    for marker, message in known.items():
        if marker in text:
            return message
    if re.search(r"\b(?:error|critical|fatal|err|ftl)\b", text):
        return f"{component} 子进程报告错误"
    return None


def log_child(data_dir, component, line, *, destination=None):
    target = destination or component
    if line.startswith(DIAGNOSTIC_PREFIX):
        if diagnostic := child_diagnostic(component, line):
            emit(data_dir, target, diagnostic_summary(diagnostic), diagnostic=diagnostic)
    elif message := child_event(component, line):
        emit(data_dir, target, message)


def latest_problem(data_dir: Path) -> str:
    recent = []
    directory = event_dir(data_dir)
    for component in ("mcp", "tunnel", "analysis", "manager"):
        for suffix in (".log", ".previous.log"):
            try:
                lines = (directory / f"{component}{suffix}").read_text(encoding="utf-8").splitlines()
            except OSError:
                continue
            for raw in reversed(lines):
                try:
                    record = json.loads(raw)
                    message = record["event"]
                    if diagnostic := record.get("diagnostic"):
                        message = diagnostic_summary(diagnostic)
                    if message.startswith(CACHE_PREFIX):
                        fields = cache_fields(message)
                        if not fields:
                            continue
                        message = cache_summary(fields)
                    if message.startswith("VIDEO_MEDIA_DIAGNOSTIC ") or any(word in message for word in ("失败", "错误", "已占用", "进程退出", "已有监听者")):
                        recent.append((record["time"], message))
                        break
                except (ValueError, KeyError):
                    continue
    if recent:
        time, description = max(recent)
        return f"{time} · {description}"
    return "暂无记录"

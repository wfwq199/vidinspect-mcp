"""Unified Streamable HTTP ASGI router: Host guard, OAuth 2.1, private video upload UI, and MCP endpoint."""

from __future__ import annotations

import base64
import asyncio
import time
import copy
import hmac
import html
import json
import logging
import re
from typing import Any
from urllib.parse import parse_qs, quote, unquote

from .security import expand_allowed_hosts, host_matches_allowlist, redact_host_paths
from .media_storage import MediaCacheAccessDenied
from .uploads import (
    UPLOAD_REF_PREFIX,
    UploadAlreadyConsumedError,
    UploadManager,
)
from .web_login import OAuthStateWriteError, SingleUserOAuthProvider
from .native_delivery import event

_UPLOAD_ROUTE_RE = re.compile(r"^/upload/(?P<upload_id>[0-9a-f]{32})$")
_LOGGER = logging.getLogger(__name__)
_VIDEO_ROUTE = re.compile(r"/v/([A-Za-z0-9_-]{43})/video\.mp4")
_LOG_QUERY_RE = re.compile(r"(\s(?:/[^\s?]*))\?[^\s\"']+")


class RedactingAccessLogFilter(logging.Filter):
    """Strip URL query strings from Uvicorn access logs so accidental ?token=/?passcode= never reach disk."""

    def filter(self, record: logging.LogRecord) -> bool:
        if isinstance(record.args, tuple) and len(record.args) >= 3:
            args_list = list(record.args)
            if isinstance(args_list[2], str) and "?" in args_list[2]:
                args_list[2] = args_list[2].split("?", 1)[0]
                record.args = tuple(args_list)
        elif isinstance(record.msg, str) and "?" in record.msg:
            record.msg = _LOG_QUERY_RE.sub(r"\1", record.msg)
        return True


def _access_filter():
    try:
        return RedactingAccessLogFilter()
    except Exception:
        # Uvicorn's AccessFormatter needs the five positional fields.
        def summary(record):
            args = record.args
            status = args[4] if isinstance(args, tuple) and len(args) >= 5 and type(args[4]) is int else 0
            record.msg = '%s - "%s %s HTTP/%s" %d'
            record.args = ("-", "HTTP", "<redacted>", "-", status)
            return True
        return summary


class PrivateTransportLog(logging.Handler):
    """The event loop can report socket resets outside the ASGI request handler."""

    def emit(self, record):
        event("transport_error" if record.levelno >= logging.ERROR else "transport_warning")


def build_redacted_uvicorn_log_config(*, private=False) -> dict[str, Any]:
    """Build a Uvicorn logging dictConfig that attaches RedactingAccessLogFilter to uvicorn.access."""
    try:
        from uvicorn.config import LOGGING_CONFIG  # type: ignore

        cfg = copy.deepcopy(LOGGING_CONFIG)
    except Exception:
        cfg = {
            "version": 1,
            "disable_existing_loggers": False,
            "formatters": {
                "default": {"format": "%(levelname)s: %(message)s"},
                "access": {"format": "%(levelname)s: %(message)s"},
            },
            "handlers": {
                "default": {"formatter": "default", "class": "logging.StreamHandler"},
                "access": {"formatter": "access", "class": "logging.StreamHandler"},
            },
            "loggers": {
                "uvicorn": {"handlers": ["default"], "level": "INFO", "propagate": False},
                "uvicorn.error": {"level": "INFO"},
                "uvicorn.access": {"handlers": ["access"], "level": "INFO", "propagate": False},
            },
        }
    cfg.setdefault("filters", {})["redact_query"] = {"()": _access_filter}
    cfg["loggers"]["uvicorn.access"]["filters"] = ["redact_query"]
    if private:
        # Uvicorn's raw request targets and exception traces can both contain capabilities.
        # Only the application's allow-listed event fields are useful on this listener.
        cfg["handlers"]["private"] = {"()": PrivateTransportLog, "level": "WARNING"}
        for name in ("uvicorn", "uvicorn.access", "uvicorn.error", "asyncio", "mcp", "video_mcp",
                     "httpx", "httpcore", "httpx2", "httpcore2"):
            cfg["loggers"][name] = {"handlers": ["private"], "level": "WARNING", "propagate": False}
    return cfg


def _byte_range(raw, size):
    if raw is None:
        return 0, size - 1
    match = re.fullmatch(rb"bytes=(\d{0,20})-(\d{0,20})", raw.strip(), re.I)
    if not match:
        return None
    first, last = match.groups()
    if not first:
        if not last or not int(last):
            return None
        return max(0, size - int(last)), size - 1
    start = int(first)
    end = min(size - 1, int(last)) if last else size - 1
    return (start, end) if start <= end else None


async def _disconnect(receive):
    while (await receive())["type"] != "http.disconnect":
        pass


async def _serve_media(delivery, key, method, raw_range, receive, send):
    began = time.monotonic()
    headers = [(b"cache-control", b"private, no-store"), (b"referrer-policy", b"no-referrer"),
               (b"x-vidinspect-media", b"1"), (b"accept-ranges", b"bytes")]

    async def start(status, length=0):
        headers.append((b"content-length", str(length).encode()))
        await send({"type": "http.response.start", "status": status, "headers": headers})
        if length == 0 or method == "HEAD":
            await send({"type": "http.response.body", "body": b""})

    if method not in {"HEAD", "GET"}:
        headers.append((b"allow", b"GET, HEAD"))
        await start(405)
        return
    with delivery.open(key) as opened:
        if opened is None:
            event("unissued" if method == "HEAD" else "missing", method=method, status=404)
            await start(404)
            return
        ticket, stream = opened
        size = ticket.media.stamp[2]
        span = _byte_range(raw_range, size)
        if not span:
            headers.append((b"content-range", f"bytes */{size}".encode()))
            await start(416)
            event("range", reference=ticket.reference, method=method, status=416)
            return
        first, last = span
        status = 200 if raw_range is None else 206
        headers.append((b"content-type", b"video/mp4"))
        if status == 206:
            headers.append((b"content-range", f"bytes {first}-{last}/{size}".encode()))
        length = last - first + 1
        event("request", reference=ticket.reference, method=method, status=status)
        await start(status, length)
        if method == "HEAD":
            return
        disconnected = asyncio.create_task(_disconnect(receive))
        sent = 0
        try:
            stream.seek(first)
            while sent < length:
                chunk = await asyncio.to_thread(stream.read, min(length - sent, 256 * 1024))
                if disconnected.done():
                    return
                if not chunk:
                    raise OSError("Media read interrupted")
                await send({"type": "http.response.body", "body": chunk, "more_body": sent + len(chunk) < length})
                sent += len(chunk)
        finally:
            disconnected.cancel()
            await asyncio.gather(disconnected, return_exceptions=True)
            event("written" if sent == length else "interrupted", reference=ticket.reference,
                  method=method, status=status, bytes=sent, elapsed_sec=round(time.monotonic() - began, 3))


def _render_upload_page(
    upload_id: str,
    *,
    already_consumed: bool,
    requires_passcode: bool,
) -> str:
    source_ref = f"{UPLOAD_REF_PREFIX}{upload_id}"
    if already_consumed:
        return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>上传已完成 - VidInspect MCP</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#0f1117; color:#e6edf3; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:16px; }}
  .card {{ background:#161b22; border:1px solid #30363d; border-radius:14px; padding:26px; max-width:520px; width:100%; }}
  .ok {{ padding:14px; border-radius:8px; background:rgba(35,134,54,.18); border:1px solid #2ea043; color:#aff5b4; font-size:14px; line-height:1.6; }}
  code {{ background:#0d1117; padding:2px 6px; border-radius:4px; color:#79c0ff; }}
</style>
</head>
<body>
  <div class="card">
    <div class="ok">该一次性上传会话已完成，原上传凭据已自动失效。<br/>请回到 ChatGPT 对话回复：<b>已上传，继续</b>（引用源：<code>{source_ref}</code>）</div>
  </div>
</body>
</html>"""

    passcode_block = ""
    if requires_passcode:
        passcode_block = f"""
    <label for="ownerPasscode">管理口令（VIDEO_MCP_OAUTH_PASSCODE）</label>
    <input id="ownerPasscode" class="field" type="password" placeholder="输入服务端管理口令" required />
"""

    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>私有本地视频上传 - VidInspect MCP</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#0f1117; color:#e6edf3; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:16px; }}
  .card {{ background:#161b22; border:1px solid #30363d; border-radius:14px; padding:26px; max-width:520px; width:100%; box-shadow:0 12px 32px rgba(0,0,0,.45); }}
  h1 {{ font-size:20px; margin:0 0 8px; }}
  p {{ color:#8b949e; font-size:14px; line-height:1.5; }}
  label {{ display:block; margin:12px 0 6px; font-size:13px; color:#c9d1d9; }}
  .field {{ width:100%; box-sizing:border-box; padding:10px 12px; border-radius:8px; border:1px solid #30363d; background:#0d1117; color:#e6edf3; font-size:14px; }}
  .drop {{ margin-top:12px; border:2px dashed #30363d; border-radius:12px; padding:26px 18px; text-align:center; cursor:pointer; background:#0d1117; transition:border-color .15s; }}
  .drop.drag {{ border-color:#58a6ff; }}
  button {{ margin-top:14px; width:100%; padding:11px 16px; border-radius:8px; border:0; background:#238636; color:#fff; font-size:15px; font-weight:600; cursor:pointer; }}
  button:disabled {{ opacity:.55; cursor:not-allowed; }}
  progress {{ width:100%; height:12px; margin-top:14px; display:none; }}
  .msg {{ margin-top:14px; font-size:14px; white-space:pre-wrap; word-break:break-all; }}
  .ok {{ margin:12px 0; padding:12px; border-radius:8px; background:rgba(35,134,54,.18); border:1px solid #2ea043; color:#aff5b4; font-size:14px; }}
  .err {{ margin:12px 0; padding:12px; border-radius:8px; background:rgba(248,81,73,.14); border:1px solid #f85149; color:#ffa198; font-size:14px; }}
  code {{ background:#0d1117; padding:2px 6px; border-radius:4px; color:#79c0ff; }}
</style>
</head>
<body>
  <div class="card">
    <h1>一次性私有本地视频上传</h1>
    <p>凭据通过浏览器本地片段与请求头传输，上传成功后立即失效。支持 MP4/MOV/MKV/WebM，引用源 <code>{source_ref}</code>。</p>
    <div id="ticketBox" style="display:none">
      <label for="ticketInput">上传凭据（若链接片段被裁剪，请粘贴对话中的 upload_ticket）</label>
      <input id="ticketInput" class="field" type="text" placeholder="粘贴 upload_ticket" />
    </div>
    {passcode_block}
    <div id="drop" class="drop">
      <input id="fileInput" type="file" accept="video/*,.mp4,.mov,.mkv,.webm,.avi,.m4v" style="display:none" />
      <div id="dropText">点击选择视频文件，或直接拖拽到此处</div>
    </div>
    <label for="subInput">可选：附带外挂字幕（.srt / .vtt / .json，将随视频一次性提交）</label>
    <input id="subInput" class="field" type="file" accept=".srt,.vtt,.json" />
    <button id="uploadBtn" type="button" disabled>开始一次性上传</button>
    <progress id="bar" value="0" max="100"></progress>
    <div id="msg" class="msg"></div>
  </div>
<script>
const uploadId = {json.dumps(upload_id)};
const sourceRef = {json.dumps(source_ref)};
const requiresPasscode = {json.dumps(requires_passcode)};
let ticket = '';

(function initTicket() {{
  const hash = (window.location.hash || '').replace(/^#/, '');
  if (hash) {{
    const params = new URLSearchParams(hash);
    ticket = (params.get('ticket') || '').trim();
    if (window.history && window.history.replaceState) {{
      window.history.replaceState(null, '', window.location.pathname);
    }}
  }}
  if (!ticket) {{
    document.getElementById('ticketBox').style.display = 'block';
  }}
}})();

const drop = document.getElementById('drop');
const input = document.getElementById('fileInput');
const subInput = document.getElementById('subInput');
const dropText = document.getElementById('dropText');
const btn = document.getElementById('uploadBtn');
const bar = document.getElementById('bar');
const msg = document.getElementById('msg');
let chosenFile = null;

function selectFile(f) {{
  if (!f) return;
  chosenFile = f;
  dropText.textContent = f.name + ' (' + (f.size / (1024 * 1024)).toFixed(2) + ' MB)';
  btn.disabled = false;
  msg.className = 'msg';
  msg.textContent = '';
}}
drop.addEventListener('click', () => input.click());
input.addEventListener('change', (e) => selectFile(e.target.files[0]));
drop.addEventListener('dragover', (e) => {{ e.preventDefault(); drop.classList.add('drag'); }});
drop.addEventListener('dragleave', () => drop.classList.remove('drag'));
drop.addEventListener('drop', (e) => {{
  e.preventDefault();
  drop.classList.remove('drag');
  if (e.dataTransfer.files.length) selectFile(e.dataTransfer.files[0]);
}});

btn.addEventListener('click', () => {{
  if (!chosenFile) return;
  const activeTicket = ticket || (document.getElementById('ticketInput').value || '').trim();
  if (!activeTicket) {{
    msg.className = 'err';
    msg.textContent = '缺少上传凭据，请从 ChatGPT 重新打开完整链接或粘贴 upload_ticket。';
    return;
  }}
  let passcode = '';
  if (requiresPasscode) {{
    passcode = (document.getElementById('ownerPasscode').value || '').trim();
    if (!passcode) {{
      msg.className = 'err';
      msg.textContent = '请输入管理口令后再上传。';
      return;
    }}
  }}
  btn.disabled = true;
  bar.style.display = 'block';
  bar.value = 0;
  msg.className = 'msg';
  msg.textContent = '正在上传...';
  const xhr = new XMLHttpRequest();
  xhr.open('POST', '/upload/' + uploadId, true);
  xhr.setRequestHeader('X-Upload-Token', activeTicket);
  if (requiresPasscode) {{
    xhr.setRequestHeader('X-Owner-Passcode', passcode);
  }}
  xhr.upload.onprogress = (ev) => {{
    if (ev.lengthComputable) bar.value = Math.round((ev.loaded / ev.total) * 100);
  }};
  xhr.onload = () => {{
    try {{
      const res = JSON.parse(xhr.responseText);
      if (xhr.status >= 200 && xhr.status < 300) {{
        bar.value = 100;
        ticket = '';
        msg.className = 'ok';
        msg.textContent = '';
        const sizeMb = (Number(res.size_bytes || 0) / (1024 * 1024)).toFixed(2);
        const fnCode = document.createElement('code');
        fnCode.textContent = String(res.filename || '');
        const bReply = document.createElement('b');
        bReply.textContent = '已上传，继续';
        const refCode = document.createElement('code');
        refCode.textContent = sourceRef;
        msg.append(
          document.createTextNode('上传成功（凭据已一次性失效）：'),
          fnCode,
          document.createTextNode(' (' + sizeMb + ' MB)'),
          document.createElement('br'),
          document.createTextNode('请回到 ChatGPT 对话回复：'),
          bReply,
          document.createTextNode('（引用源：'),
          refCode,
          document.createTextNode('）')
        );
      }} else {{
        btn.disabled = false;
        msg.className = 'err';
        msg.textContent = '上传失败：' + (res.message || res.error || xhr.statusText);
      }}
    }} catch (_) {{
      btn.disabled = false;
      msg.className = 'err';
      msg.textContent = '上传失败（HTTP ' + xhr.status + '）';
    }}
  }};
  xhr.onerror = () => {{
    btn.disabled = false;
    msg.className = 'err';
    msg.textContent = '网络错误，上传中断。';
  }};
  const subFile = subInput.files && subInput.files[0];
  if (subFile) {{
    const fd = new FormData();
    fd.append('video', chosenFile, chosenFile.name);
    fd.append('subtitle', subFile, subFile.name);
    xhr.send(fd);
  }} else {{
    xhr.setRequestHeader('Content-Type', chosenFile.type || 'application/octet-stream');
    xhr.setRequestHeader('X-Filename', encodeURIComponent(chosenFile.name));
    xhr.send(chosenFile);
  }}
}});
</script>
</body>
</html>"""


def _settings_login(owner):
    header = '{"X-Owner-Passcode": value}' if owner else '{"Authorization": "Bearer " + value}'
    return f"""<!doctype html><html lang="zh"><meta charset="utf-8"><title>登录设置</title>
    <form id="login"><label>管理口令或访问令牌 <input type="password" required></label>
    <button>登录设置</button><p role="alert"></p></form>
    <script>
    document.querySelector("form").onsubmit = async event => {{
      event.preventDefault();
      const value = document.querySelector("input").value.trim();
      const response = await fetch("/settings", {{headers: {header}, cache: "no-store"}});
      if (!response.ok) {{ document.querySelector("p").textContent = "无法打开设置，请核对凭据和配置。"; return; }}
      const page = await response.text();
      document.open(); document.write(page); document.close();
    }};
    </script></html>"""


def _render_settings_page(
    *,
    default_engine: str,
    media_resolution: str,
    thinking_level: str = "auto",
    profile_analysis: dict,
    requires_passcode: bool,
    requires_bearer: bool,
) -> str:
    def _opt(current: str, value: str, label: str) -> str:
        sel = " selected" if current == value else ""
        return f'<option value="{value}"{sel}>{label}</option>'

    engine_opts = "\n".join(
        [
            _opt(default_engine, "auto", "auto（有 Gemini Key 走原生音画，无 Key 自动降级本地）"),
            _opt(default_engine, "local", "local（默认免费走本地 FFmpeg/字幕，按需手动指定 Gemini）"),
            _opt(default_engine, "gemini", "gemini（强制默认走 Gemini 原生音画 + BGM）"),
        ]
    )
    res_opts = "\n".join(
        [
            _opt(media_resolution, "low", "low（省钱长视频模式：约省 60%~70% Gemini Token / 320x180 拼图）"),
            _opt(media_resolution, "medium", "medium（标准平衡模式：默认 480x270 拼图）"),
            _opt(media_resolution, "high", "high（高精度细节模式：最高视觉清晰度 / 720x405 拼图）"),
        ]
    )
    think_opts = "\n".join(
        [
            _opt(thinking_level, "auto", "auto（跟随模型默认思考强度）"),
            _opt(thinking_level, "minimal", "minimal（极简思考：最快、最省）"),
            _opt(thinking_level, "low", "low（低思考强度：兼顾速度与基本推理）"),
            _opt(thinking_level, "medium", "medium（中思考强度：推荐平衡档位）"),
            _opt(thinking_level, "high", "high（高思考强度：深度分析复杂视频）"),
            _opt(thinking_level, "xhigh", "xhigh（最高思考强度）"),
        ]
    )
    model_fields = "\n".join(
        f'<label for="{name}VideoModel">{name.title()} 默认 Gemini 模型</label>'
        f'<input id="{name}VideoModel" class="field" type="text" '
        f'value="{html.escape(profile_analysis[name]["gemini_video_model"], quote=True)}" required />'
        for name in ("free", "paid")
    )
    auth_block = ""
    if requires_passcode:
        auth_block = f"""
    <label for="ownerPasscode">管理口令（VIDEO_MCP_OAUTH_PASSCODE）</label>
    <input id="ownerPasscode" class="field" type="password" placeholder="输入服务端管理口令以保存切换" required />
"""
    elif requires_bearer:
        auth_block = f"""
    <label for="bearerToken">访问令牌（VIDEO_MCP_AUTH_TOKEN）</label>
    <input id="bearerToken" class="field" type="password" placeholder="输入 Bearer 令牌以保存切换" required />
"""
    return f"""<!doctype html>
<html lang="zh-CN">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width,initial-scale=1" />
<title>引擎与分辨率开关 - VidInspect MCP</title>
<style>
  body {{ font-family: system-ui, -apple-system, sans-serif; background:#0f1117; color:#e6edf3; display:flex; align-items:center; justify-content:center; min-height:100vh; margin:0; padding:16px; }}
  .card {{ background:#161b22; border:1px solid #30363d; border-radius:14px; padding:26px; max-width:520px; width:100%; box-shadow:0 12px 32px rgba(0,0,0,.45); }}
  h1 {{ font-size:20px; margin:0 0 8px; }}
  p {{ color:#8b949e; font-size:14px; line-height:1.5; }}
  label {{ display:block; margin:14px 0 6px; font-size:13px; color:#c9d1d9; }}
  select, .field {{ width:100%; box-sizing:border-box; padding:10px 12px; border-radius:8px; border:1px solid #30363d; background:#0d1117; color:#e6edf3; font-size:14px; }}
  button {{ margin-top:18px; width:100%; padding:11px 16px; border-radius:8px; border:0; background:#238636; color:#fff; font-size:15px; font-weight:600; cursor:pointer; }}
  .msg {{ margin-top:14px; font-size:14px; }}
  .ok {{ padding:10px 12px; border-radius:8px; background:rgba(35,134,54,.18); border:1px solid #2ea043; color:#aff5b4; }}
  .err {{ padding:10px 12px; border-radius:8px; background:rgba(248,81,73,.14); border:1px solid #f85149; color:#ffa198; }}
</style>
</head>
<body>
  <div class="card">
    <h1>默认引擎与分辨率实时开关</h1>
    <p>保存后立即生效并持久化，无需重启服务；单次对话里仍可随时口头指定覆盖（如“这次用 Gemini 高分辨率看”）。</p>
    <label for="defaultEngine">默认解析引擎</label>
    <select id="defaultEngine">{engine_opts}</select>
    <label for="mediaResolution">默认视频分辨率档位</label>
    <select id="mediaResolution">{res_opts}</select>
    <label for="thinkingLevel">Gemini 思考强度（Thinking Level）</label>
    <select id="thinkingLevel">{think_opts}</select>
    {model_fields}
    {auth_block}
    <button id="saveBtn" type="button">保存并立即生效</button>
    <div id="msg" class="msg"></div>
  </div>
<script>
const requiresPasscode = {json.dumps(requires_passcode)};
const requiresBearer = {json.dumps(requires_bearer)};
document.getElementById('saveBtn').addEventListener('click', async () => {{
  const msg = document.getElementById('msg');
  const headers = {{ 'Content-Type': 'application/json' }};
  if (requiresPasscode) {{
    const p = (document.getElementById('ownerPasscode').value || '').trim();
    if (!p) {{ msg.className = 'msg err'; msg.textContent = '请输入管理口令。'; return; }}
    headers['X-Owner-Passcode'] = p;
  }} else if (requiresBearer) {{
    const t = (document.getElementById('bearerToken').value || '').trim();
    if (!t) {{ msg.className = 'msg err'; msg.textContent = '请输入访问令牌。'; return; }}
    headers['Authorization'] = 'Bearer ' + t;
  }}
  const body = JSON.stringify({{
    default_engine: document.getElementById('defaultEngine').value,
    media_resolution: document.getElementById('mediaResolution').value,
    thinking_level: document.getElementById('thinkingLevel').value,
    profile_analysis: {{
      free: {{ gemini_video_model: document.getElementById('freeVideoModel').value.trim() }},
      paid: {{ gemini_video_model: document.getElementById('paidVideoModel').value.trim() }},
    }},
  }});
  try {{
    const resp = await fetch('/settings', {{ method: 'POST', headers, body }});
    const data = await resp.json();
    if (resp.ok) {{
      msg.className = 'msg ok';
      msg.textContent = '已保存并生效。';
    }} else {{
      msg.className = 'msg err';
      msg.textContent = '保存失败：' + (data.message || data.error || resp.status);
    }}
  }} catch (_) {{
    msg.className = 'msg err';
    msg.textContent = '网络错误，保存失败。';
  }}
}});
</script>
</body>
</html>"""


class VideoHttpASGIApp:
    """ASGI wrapper combining Host checks, OAuth 2.1, static Bearer fallback, Upload UI, Settings UI, and MCP app."""

    def __init__(
        self,
        mcp_app: Any,
        *,
        mcp_path: str = "/mcp",
        allowed_hosts: list[str] | None = None,
        disable_host_check: bool = False,
        static_auth_token: str = "",
        oauth_provider: SingleUserOAuthProvider | None = None,
        upload_manager: UploadManager | None = None,
        service: Any = None,
        delivery=None,
    ) -> None:
        self.app = mcp_app
        self.mcp_path = "/" + mcp_path.strip().lstrip("/")
        self._disable_host_check = disable_host_check
        self.delivery = delivery
        self._allowed_hosts = allowed_hosts if delivery else expand_allowed_hosts(allowed_hosts)
        self._static_secret = static_auth_token.strip().encode("utf-8") if static_auth_token.strip() else b""
        self.oauth = oauth_provider
        self.uploads = upload_manager
        self.service = service

    async def _read_body(self, receive: Any, *, max_bytes: int = 2 * 1024 * 1024) -> bytes | None:
        buf = bytearray()
        while True:
            event = await receive()
            if event.get("type") != "http.request":
                return None  # Never process a partial body after http.disconnect.
            chunk = event.get("body", b"")
            if chunk:
                buf.extend(chunk)
                if len(buf) > max_bytes:
                    raise ValueError("Request body too large.")
            if not event.get("more_body", False):
                break
        return bytes(buf)

    async def _send_bytes(
        self,
        send: Any,
        status: int,
        body: bytes,
        content_type: str,
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        headers: list[tuple[bytes, bytes]] = [
            (b"content-type", content_type.encode("ascii")),
            (b"content-length", str(len(body)).encode("ascii")),
            (b"cache-control", b"no-store"),
            (b"referrer-policy", b"no-referrer"),
        ]
        if extra_headers:
            headers.extend(extra_headers)
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body})

    async def _send_json(
        self,
        send: Any,
        status: int,
        payload: dict[str, Any],
        extra_headers: list[tuple[bytes, bytes]] | None = None,
    ) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        await self._send_bytes(send, status, body, "application/json; charset=utf-8", extra_headers=extra_headers)

    async def _send_html(self, send: Any, status: int, body: str) -> None:
        await self._send_bytes(send, status, body.encode("utf-8"), "text/html; charset=utf-8")

    async def _send_redirect(self, send: Any, location: str) -> None:
        await self._send_bytes(
            send,
            302,
            b"",
            "text/plain; charset=utf-8",
            extra_headers=[(b"location", location.encode("ascii"))],
        )

    def _extract_bearer(self, headers: dict[bytes, bytes]) -> str:
        raw = headers.get(b"authorization", b"").decode("latin-1", errors="ignore").strip()
        parts = raw.split(None, 1)
        if len(parts) == 2 and parts[0].lower() == "bearer":
            return parts[1].strip()
        return ""

    def _extract_basic_auth(self, headers: dict[bytes, bytes]) -> tuple[str, str]:
        raw = headers.get(b"authorization", b"").decode("latin-1", errors="ignore").strip()
        parts = raw.split(None, 1)
        if len(parts) != 2 or parts[0].lower() != "basic":
            return "", ""
        try:
            decoded = base64.b64decode(parts[1].strip()).decode("utf-8")
            if ":" in decoded:
                cid, csec = decoded.split(":", 1)
                return cid, csec
        except Exception:
            pass
        return "", ""

    def _authorize_mcp_request(self, headers: dict[bytes, bytes]) -> tuple[bool, str]:
        if self.oauth is None and not self._static_secret:
            return True, "ok"
        token = self._extract_bearer(headers)
        if not token:
            return False, "missing_token"
        if self._static_secret and hmac.compare_digest(token.encode("utf-8"), self._static_secret):
            return True, "ok"
        if self.oauth is not None:
            return self.oauth.verify_access_token_detailed(token, required_scope="mcp:tools")
        return False, "invalid_token"

    def _is_mcp_authorized(self, headers: dict[bytes, bytes]) -> bool:
        ok, _ = self._authorize_mcp_request(headers)
        return ok

    async def _handle_oauth_route(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[bytes, bytes],
        receive: Any,
        send: Any,
    ) -> bool:
        if self.oauth is None:
            return False

        def error(code, exc):
            if self.delivery:
                return {"error": code}
            return {"error": code, "error_description": str(exc)}

        prm_scoped = f"/.well-known/oauth-protected-resource{self.mcp_path}"
        if method == "GET" and path in {"/.well-known/oauth-protected-resource", prm_scoped}:
            await self._send_json(send, 200, self.oauth.protected_resource_metadata())
            return True

        if method == "GET" and path in {
            "/.well-known/oauth-authorization-server",
            "/.well-known/openid-configuration",
        }:
            await self._send_json(send, 200, self.oauth.authorization_server_metadata())
            return True

        if method == "POST" and path == "/oauth/register":
            try:
                raw = await self._read_body(receive, max_bytes=256 * 1024)
                if raw is None:
                    return True
                payload = json.loads(raw.decode("utf-8"))
                resp = self.oauth.register_client(payload)
                await self._send_json(send, 201, resp)
            except OAuthStateWriteError as exc:
                await self._send_json(send, 503, error("temporarily_unavailable", exc))
            except Exception as exc:
                await self._send_json(send, 400, error("invalid_client_metadata", exc))
            return True

        if path == "/oauth/authorize":
            if method == "GET":
                params = {k: vals[0] for k, vals in query.items() if vals}
                try:
                    page = self.oauth.render_authorize_page(params)
                    await self._send_html(send, 200, page)
                except Exception as exc:
                    await self._send_json(send, 400, error("invalid_request", exc))
                return True
            if method == "POST":
                try:
                    raw = await self._read_body(receive, max_bytes=128 * 1024)
                    if raw is None:
                        return True
                    form = {k: vals[0] for k, vals in parse_qs(raw.decode("utf-8"), keep_blank_values=True).items() if vals}
                    status, redirect_url, html_body = self.oauth.handle_authorize_submit(form)
                    if status == 302 and redirect_url:
                        await self._send_redirect(send, redirect_url)
                    else:
                        await self._send_html(send, status, html_body)
                except Exception as exc:
                    await self._send_json(send, 400, error("invalid_request", exc))
                return True

        if method == "POST" and path == "/oauth/token":
            try:
                raw = await self._read_body(receive, max_bytes=128 * 1024)
                if raw is None:
                    return True
                ctype = headers.get(b"content-type", b"").decode("latin-1", errors="ignore").lower()
                if "application/json" in ctype:
                    raw_obj = json.loads(raw.decode("utf-8"))
                    form = {str(k): str(v) for k, v in raw_obj.items() if v is not None}
                else:
                    form = {k: vals[0] for k, vals in parse_qs(raw.decode("utf-8"), keep_blank_values=True).items() if vals}
                basic_id, basic_secret = self._extract_basic_auth(headers)
                token_payload = self.oauth.exchange_token(
                    form, basic_client_id=basic_id, basic_client_cred=basic_secret
                )
                await self._send_json(send, 200, token_payload)
            except OAuthStateWriteError as exc:
                await self._send_json(send, 503, error("temporarily_unavailable", exc))
            except PermissionError as exc:
                await self._send_json(send, 400, error("invalid_grant", exc))
            except Exception as exc:
                await self._send_json(send, 400, error("invalid_request", exc))
            return True

        return False

    async def _handle_upload_route(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[bytes, bytes],
        receive: Any,
        send: Any,
    ) -> bool:
        if self.uploads is None:
            return False
        match = _UPLOAD_ROUTE_RE.match(path)
        if not match:
            return False

        # Strictly reject credentials in URL query strings so access logs can never record them.
        if "token" in query or "ticket" in query or "passcode" in query:
            await self._send_json(
                send,
                400,
                {
                    "error": "credentials_in_query_forbidden",
                    "message": "Upload tickets and passcodes must not be sent in URL query strings; use #ticket fragment + X-Upload-Token / X-Owner-Passcode headers.",
                },
            )
            return True

        upload_id = match.group("upload_id")

        if method == "GET":
            existing = self.uploads.load_record(upload_id)
            already_consumed = bool(existing is not None and existing.consumed)
            page = _render_upload_page(
                upload_id,
                already_consumed=already_consumed,
                requires_passcode=self.oauth is not None,
            )
            await self._send_html(send, 200, page)
            return True

        if method in {"POST", "PUT"}:
            self.uploads.cleanup_expired()
            ticket = headers.get(b"x-upload-token", b"").decode("latin-1", errors="ignore").strip()
            try:
                claims = self.uploads.verify_ticket(upload_id, ticket)
            except UploadAlreadyConsumedError as exc:
                await self._send_json(send, 409, {"error": "already_consumed", "message": str(exc)})
                return True
            except PermissionError as exc:
                await self._send_json(send, 403, {"error": "forbidden", "message": str(exc)})
                return True

            if self.oauth is not None:
                passcode = headers.get(b"x-owner-passcode", b"").decode("utf-8", errors="ignore").strip()
                if not self.oauth.verify_admin_passphrase(passcode):
                    await self._send_json(
                        send,
                        401,
                        {"error": "passcode_required", "message": "Missing or invalid X-Owner-Passcode."},
                    )
                    return True

            ctype = headers.get(b"content-type", b"").decode("latin-1", errors="ignore")
            raw_cl = headers.get(b"content-length", b"").decode("latin-1", errors="ignore").strip()
            expected_cl: int | None = None
            if raw_cl:
                if not raw_cl.isdigit():
                    await self._send_json(send, 400, {"error": "bad_request", "message": "Invalid Content-Length header."})
                    return True
                expected_cl = int(raw_cl)
            try:
                if "multipart/form-data" in ctype.lower():
                    updated = await self.uploads.save_uploaded_asgi_multipart(
                        claims, ctype, receive, expected_content_length=expected_cl
                    )
                else:
                    raw_name = headers.get(b"x-filename", b"").decode("utf-8", errors="ignore") or "video.mp4"
                    filename = unquote(raw_name)
                    updated = await self.uploads.save_uploaded_asgi_raw(
                        claims, filename, receive, expected_content_length=expected_cl
                    )
            except UploadAlreadyConsumedError as exc:
                await self._send_json(send, 409, {"error": "already_consumed", "message": str(exc)})
                return True
            except TimeoutError:
                await self._send_json(send, 409, {"error": "upload_in_progress", "message": "Another upload is committing."})
                return True
            except ValueError as exc:
                await self._send_json(send, 400, {"error": "bad_request", "message": str(exc)})
                return True
            except MediaCacheAccessDenied as exc:
                message = ("The upload is in use. Try again later." if exc.busy else
                           "Cannot store this upload. Check server storage permissions.")
                await self._send_json(send, 500, {"error": "upload_storage_failed", "message": message,
                                                  "diagnostic_id": exc.video_diagnostic_id})
                return True

            await self._send_json(send, 200, updated.to_public_dict())
            return True

        await self._send_json(send, 405, {"error": "method_not_allowed"})
        return True

    async def _handle_settings_route(
        self,
        method: str,
        path: str,
        query: dict[str, list[str]],
        headers: dict[bytes, bytes],
        receive: Any,
        send: Any,
    ) -> bool:
        if self.service is None or path != "/settings":
            return False

        if "token" in query or "ticket" in query or "passcode" in query:
            await self._send_json(
                send,
                400,
                {
                    "error": "credentials_in_query_forbidden",
                    "message": "Credentials must not be sent in URL query strings.",
                },
            )
            return True

        if self.oauth is None and not self._static_secret:
            await self._send_json(send, 401, {"error": "authorization_required"})
            return True

        if method == "GET":
            accept = headers.get(b"accept", b"").decode("latin-1").lower()
            wants_json = "application/json" in accept and "text/html" not in accept
            owner = headers.get(b"x-owner-passcode", b"").decode("utf-8", errors="ignore").strip()
            if not (self._is_mcp_authorized(headers) or
                    (self.oauth and owner and self.oauth.verify_admin_passphrase(owner))):
                if wants_json or owner or b"authorization" in headers:
                    await self._send_json(send, 401, {"error": "unauthorized"})
                else:
                    await self._send_html(send, 200, _settings_login(self.oauth is not None))
                return True
            try:
                prefs = self.service.get_runtime_preferences()
            except ValueError as exc:
                await self._send_json(send, 500, {"error": "settings_invalid", "message": redact_host_paths(str(exc))})
                return True
            if wants_json:
                await self._send_json(send, 200, prefs)
                return True
            page = _render_settings_page(
                default_engine=prefs["default_engine"],
                media_resolution=prefs["media_resolution"],
                thinking_level=prefs.get("thinking_level", "auto"),
                profile_analysis=prefs["profile_analysis"],
                requires_passcode=self.oauth is not None,
                requires_bearer=self.oauth is None and bool(self._static_secret),
            )
            await self._send_html(send, 200, page)
            return True

        if method == "POST":
            try:
                raw = await self._read_body(receive, max_bytes=32 * 1024)
                if raw is None:
                    return True
                ctype = headers.get(b"content-type", b"").decode("latin-1", errors="ignore").lower()
                if "application/json" in ctype:
                    payload = json.loads(raw.decode("utf-8"))
                    if not isinstance(payload, dict):
                        raise ValueError("JSON body must be an object.")
                else:
                    payload = {
                        k: vals[0]
                        for k, vals in parse_qs(raw.decode("utf-8"), keep_blank_values=True).items()
                        if vals
                    }
            except Exception as exc:
                await self._send_json(send, 400, {"error": "bad_request", "message": redact_host_paths(str(exc))})
                return True

            if self.oauth is not None:
                passcode = (
                    headers.get(b"x-owner-passcode", b"").decode("utf-8", errors="ignore").strip()
                    or str(payload.get("passcode") or "").strip()
                )
                if not self.oauth.verify_admin_passphrase(passcode):
                    await self._send_json(
                        send,
                        401,
                        {"error": "passcode_required", "message": "Missing or invalid X-Owner-Passcode."},
                    )
                    return True
            elif self._static_secret:
                if not self._is_mcp_authorized(headers):
                    await self._send_json(
                        send,
                        401,
                        {"error": "unauthorized", "message": "Missing or invalid Bearer token."},
                    )
                    return True

            try:
                if "gemini_video_model" in payload:
                    raise ValueError("Set a default model separately for each Profile in profile_analysis.")
                updated = self.service.update_runtime_preferences(
                    default_engine=payload.get("default_engine"),
                    media_resolution=payload.get("media_resolution"),
                    thinking_level=payload.get("thinking_level"),
                    profile_analysis=payload.get("profile_analysis"),
                )
            except ValueError as exc:
                await self._send_json(send, 400, {"error": "bad_request", "message": redact_host_paths(str(exc))})
                return True

            await self._send_json(send, 200, {"ok": True, **updated})
            return True

        await self._send_json(send, 405, {"error": "method_not_allowed"})
        return True

    def _mcp_scope(self, scope: dict[str, Any]) -> dict[str, Any] | None:
        """Match only the configured MCP endpoint and give the SDK a local ASGI path.

        The SDK app is called directly, not mounted under the proxy's root_path.
        Starlette strips root_path during route matching, so a proxy/tunnel that
        reports root_path=/mcp and path=/mcp would otherwise match an empty path.
        Accept a single trailing-slash variant without a redirect (POST/DELETE
        must keep their method, headers and body). Never rewrite unrelated URLs.
        """
        path = str(scope.get("path", "/"))
        root = str(scope.get("root_path", "") or "").rstrip("/")
        canonical = self.mcp_path
        accepted = {canonical}
        if canonical != "/":
            accepted.add(canonical[:-1] if canonical.endswith("/") else canonical + "/")
        # ASGI servers differ: path may include the mounting prefix or already
        # be relative to it. Match the explicit endpoint before stripping it.
        relative = path[len(root):] if root and path.startswith(root + "/") else path
        if path not in accepted and relative not in accepted:
            return None
        child = dict(scope)
        child["path"] = canonical
        child["raw_path"] = quote(canonical, safe="/").encode("ascii")
        child["root_path"] = ""
        return child

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        if scope.get("type") != "http":
            await self.app(scope, receive, send)
            return

        headers = {k.lower(): v for k, v in scope.get("headers", [])}

        if not self._disable_host_check:
            raw_host = headers.get(b"host", b"").decode("latin-1", errors="ignore")
            if not host_matches_allowlist(raw_host, self._allowed_hosts):
                await self._send_json(
                    send,
                    421,
                    {"error": "misdirected_request", "message": "Invalid Host header"},
                )
                return

        method = str(scope.get("method", "GET")).upper()
        path = str(scope.get("path", "/"))
        raw_qs = scope.get("query_string", b"").decode("latin-1", errors="ignore")
        query = parse_qs(raw_qs, keep_blank_values=True)

        if await self._handle_oauth_route(method, path, query, headers, receive, send):
            return

        if self.delivery:
            match = _VIDEO_ROUTE.fullmatch(path)
            if match and not raw_qs:
                ranges = [v for k, v in scope["headers"] if k.lower() == b"range"]
                await _serve_media(self.delivery, match[1], method, b",".join(ranges) if ranges else None, receive, send)
                return
            if path not in (self.mcp_path, self.mcp_path + "/"):
                await self._send_bytes(send, 404, b"", "text/plain")
                return

        if await self._handle_upload_route(method, path, query, headers, receive, send):
            return

        if await self._handle_settings_route(method, path, query, headers, receive, send):
            return

        authed, auth_reason = self._authorize_mcp_request(headers)
        if not authed:
            if auth_reason == "insufficient_scope":
                www_auth = (
                    self.oauth.www_authenticate_header() + ', error="insufficient_scope", scope="mcp:tools"'
                    if self.oauth is not None
                    else 'Bearer error="insufficient_scope", scope="mcp:tools"'
                )
                await self._send_json(
                    send,
                    403,
                    {"error": "insufficient_scope", "message": "Access token lacks required mcp:tools scope"},
                    extra_headers=[(b"www-authenticate", www_auth.encode("ascii"))],
                )
                return
            www_auth = (
                self.oauth.www_authenticate_header()
                if self.oauth is not None
                else 'Bearer realm="vidinspect-mcp"'
            )
            await self._send_json(
                send,
                401,
                {"error": "unauthorized", "message": f"Authorization failed ({auth_reason})"},
                extra_headers=[(b"www-authenticate", www_auth.encode("ascii"))],
            )
            return

        child_scope = self._mcp_scope(scope)
        if child_scope is None:
            await self._send_json(send, 404, {"error": "not_found", "message": "Unknown MCP endpoint"})
            return

        async def report_response(event: dict[str, Any]) -> None:
            if event.get("type") == "http.response.start" and event.get("status") == 404:
                # Distinguish a route failure from SDK session errors without
                # logging any token, session ID, request body or query string.
                content_type = next((v for k, v in event.get("headers", [])
                                     if k.lower() == b"content-type"), b"")
                kind = "json" if b"application/json" in content_type.lower() else "non-json"
                _LOGGER.warning(
                    "MCP SDK returned 404 after endpoint normalization: response=%s, session_header=%s. "
                    "JSON may indicate an expired/unknown MCP session; non-JSON may indicate a route mismatch.",
                    kind, "present" if b"mcp-session-id" in headers else "absent",
                )
            await send(event)

        await self.app(child_scope, receive, report_response)

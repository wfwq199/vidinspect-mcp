"""Task Scheduler commands and read-only service probes."""

from __future__ import annotations

import json
import os
import subprocess
import time
from urllib.error import HTTPError, URLError
from urllib.request import ProxyHandler, Request, build_opener

from .config import COMPONENTS, ROOT, Config
from .events import emit, latest_problem
from .supervisor import is_listening

TASK_STATES = {
    "Missing": "待安装", "Running": "正在运行", "Ready": "就绪／已停止",
    "Queued": "等待运行", "Disabled": "已禁用", "Unknown": "状态未知",
}
CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0)


class OperationError(RuntimeError):
    """An error whose message can safely be displayed to the user."""


def task_control(config: Config, operation: str, component: str) -> dict:
    powershell = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                              "WindowsPowerShell", "v1.0", "powershell.exe")
    try:
        proc = subprocess.run(
            [powershell, "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-File",
             str(ROOT / "scripts" / "task-control.ps1"), "-ConfigPath", str(config.config_file),
             "-Operation", operation, "-Component", component],
            capture_output=True, encoding="utf-8", errors="replace", timeout=22,
            creationflags=CREATE_NO_WINDOW,
        )
    except subprocess.TimeoutExpired as exc:
        raise OperationError("Windows 任务计划查询超时。") from exc
    if proc.returncode:
        if "different installation" in proc.stderr:
            raise OperationError("任务名由其他安装占用。")
        if "Install the Manager task" in proc.stderr:
            raise OperationError("请先安装 Manager 的开机任务。")
        raise OperationError(f"Windows 任务计划命令失败（状态码 {proc.returncode}）。")
    return json.loads(proc.stdout)


def control_all(config: Config, operation: str) -> str:
    states = {part: task_control(config, "status", part)["state"] for part in COMPONENTS}
    if "Missing" in states.values():
        raise OperationError("请先安装两个 Manager 开机任务。")
    if "Disabled" in states.values() and operation != "stop":
        raise OperationError("请先启用两个 Manager 开机任务。")
    if operation in {"start", "restart"} and states["mcp"] not in {"Running", "Queued"} and is_listening(config.port):
        raise OperationError(f"端口 {config.port} 正由现有进程使用。先完成 MCP 迁移再启停 Manager 任务。")
    if operation in {"stop", "restart"}:
        for part in reversed(COMPONENTS):
            task_control(config, "stop", part)
    if operation in {"start", "restart"}:
        for part in COMPONENTS:
            task_control(config, "start", part)
    return "已向 Windows 任务计划提交操作。"


def http_status(url: str, *, local: bool = False, initialize: bool = False, timeout: int = 4) -> int | None:
    opener = build_opener(ProxyHandler({})) if local else build_opener()
    if initialize:
        request = Request(
            url, data=b'{"jsonrpc":"2.0","id":1,"method":"initialize","params":{}}',
            headers={"Content-Type": "application/json", "Accept": "application/json, text/event-stream"},
        )
    else:
        request = Request(url)
    try:
        with opener.open(request, timeout=timeout) as response:
            return response.status
    except HTTPError as exc:
        return exc.code
    except (OSError, URLError):
        return None


def probe_runtime(config: Config) -> dict:
    code = (
        "import json, video_mcp; from video_mcp.config import Settings, use_project_settings; use_project_settings(); "
        "from video_mcp.service import VideoMCPService; "
        "print(json.dumps({'version':video_mcp.__version__, "
        "'environment':VideoMCPService(Settings.from_env()).check_environment()}, ensure_ascii=True))"
    )
    result = subprocess.run(
        [str(config.python), "-B", "-c", code], cwd=config.project, env=config.child_environment(),
        capture_output=True, encoding="utf-8", errors="replace", timeout=20,
        creationflags=CREATE_NO_WINDOW,
    )
    if result.returncode:
        raise OperationError("项目 Python 无法运行 check_environment。")
    return json.loads(result.stdout)


def listener_pid(port: int) -> str:
    try:
        result = subprocess.run(
            ["netstat.exe", "-ano", "-p", "tcp"], capture_output=True, text=True,
            errors="replace", timeout=3, creationflags=CREATE_NO_WINDOW,
        )
        for line in result.stdout.splitlines():
            fields = line.split()
            if len(fields) >= 5 and fields[1] == f"127.0.0.1:{port}" and fields[2].endswith(":0"):
                return fields[-1]
    except (OSError, subprocess.TimeoutExpired):
        pass
    return "未知"


def service_checks(config: Config, *, full: bool = False) -> dict[str, str]:
    local = config.local_url
    labels = {}
    for part, display in (("mcp", "MCP"), ("tunnel", "Cloudflare")):
        try:
            state = task_control(config, "status", part)
            labels[f"{display} 任务"] = TASK_STATES.get(state["state"], state["state"])
            if state["state"] != "Missing":
                labels[f"{display} 上次运行"] = "从未运行" if state["last_result"] == 267011 else (
                    f'{state["last_run"]}（结果 {state["last_result"]}）'
                )
        except (OperationError, OSError, ValueError):
            labels[f"{display} 任务"] = "状态读取失败"
    expected = "/.well-known/oauth-protected-resource/mcp"
    as_metadata = "/.well-known/oauth-authorization-server"
    mcp_status = http_status(f"{local}/mcp", local=True, initialize=True)
    if is_listening(config.port):
        labels["本机 MCP"] = f"127.0.0.1:{config.port} · PID {listener_pid(config.port)}"
    else:
        labels["本机 MCP"] = "端口未监听"
    labels["Streamable HTTP"] = "401 · 匿名访问被正确拒绝" if mcp_status == 401 else str(mcp_status or "未连接")
    oauth = http_status(f"{local}{expected}", local=True)
    labels["OAuth 保护资源"] = str(oauth or "未连接")
    tunnel = http_status(f"http://127.0.0.1:{config.tunnel_metrics_port}/ready", local=True)
    labels["隧道连接"] = "Cloudflare metrics 就绪" if tunnel == 200 else (
        f"Cloudflare metrics HTTP {tunnel}" if tunnel is not None else "未取得此实例的 metrics"
    )
    labels["最近异常"] = latest_problem(config.data_dir)
    if full:
        labels["OAuth 授权发现"] = str(http_status(f"{local}{as_metadata}", local=True) or "未连接")
        public = http_status(config.public_base_url + expected)
        labels["公网 MCP"] = f"HTTP {public}" if public is not None else "连接失败"
        try:
            runtime = probe_runtime(config)
            environment = runtime["environment"]
            labels["MCP 版本"] = runtime["version"]
            labels["Python"] = environment["python_version"]
            profiles = environment["api_profiles"]["profiles"]
            for name, profile in profiles.items():
                labels[f"{name.title()} 默认模型"] = profile["defaults"]["gemini_video_model"]

            for dependency in environment["dependencies"]:
                labels[dependency["name"]] = "就绪" if dependency["available"] else "未检测到"
        except (OperationError, OSError, ValueError, subprocess.TimeoutExpired):
            labels["项目依赖"] = "检查失败"
    return labels


def perform_control(config: Config, operation: str, component: str) -> str:
    if component == "all":
        return control_all(config, operation)
    if component == "mcp" and operation in {"start", "restart"} and is_listening(config.port):
        if task_control(config, "status", component)["state"] not in {"Running", "Queued"}:
            raise OperationError(f"端口 {config.port} 正由现有进程使用。先完成 MCP 迁移再启停 Manager 任务。")
    state = task_control(config, operation, component)["state"]
    emit(config.data_dir, "manager", f"{component}：已提交 {operation}（{state}）")
    return f"任务状态 · {TASK_STATES.get(state, state)}"

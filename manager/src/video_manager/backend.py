"""Invoke the configured MCP Python environment from the desktop."""

from __future__ import annotations

import json
import subprocess

from .config import ROOT, Config
from .events import log_child
from .operations import OperationError
from .supervisor import WindowsJob

WORKER_TIMEOUT = 45 * 60


def call_backend(config: Config, operation: str, payload: dict | None = None) -> dict:
    arguments = [str(config.python), "-B", str(ROOT / "backend_worker.py"), "--config",
                 str(config.config_file), operation]
    try:
        with WindowsJob() as job, job.start(
            arguments, cwd=config.project, env=config.child_environment(),
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8",
            errors="replace",
        ) as process:
            try:
                stdout, stderr = process.communicate(
                    json.dumps(payload or {}, ensure_ascii=False), timeout=WORKER_TIMEOUT,
                )
            except subprocess.TimeoutExpired as exc:
                job.terminate()
                process.communicate()
                raise OperationError("分析进程等待超时，已停止。请先检查已保存结果和用量记录。") from exc
    except OSError as exc:
        raise OperationError("无法启动项目 Python 或读取工作目录。") from exc
    for line in stderr.splitlines():
        log_child(config.data_dir, "mcp", line, destination="analysis")
    try:
        result = json.loads(stdout)
    except (ValueError, TypeError) as exc:
        raise OperationError(f"分析进程未返回有效结果（退出码 {process.returncode}）。") from exc
    if "error" in result:
        raise OperationError(result["error"])
    return result

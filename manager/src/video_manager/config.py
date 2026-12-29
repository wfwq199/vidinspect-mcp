"""Settings shared by the desktop and the two Windows tasks."""

from __future__ import annotations

import json
import os
import re
import shutil
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

ROOT = Path(__file__).resolve().parents[2]
COMPONENTS = ("mcp", "tunnel")
TASK_NAMES = {"mcp": "VidInspect Local - MCP", "tunnel": "VidInspect Local - Cloudflare"}


def executable(name: str, candidates: tuple[Path, ...] = ()) -> str:
    for path in candidates:
        try:
            if path.is_file():
                return str(path)
        except OSError:
            continue
    return shutil.which(name) or name


@dataclass(frozen=True)
class Config:
    config_file: Path
    project: Path
    data_dir: Path
    python: Path
    port: int
    public_base_url: str
    cloudflared: str
    tunnel_name: str
    tunnel_config: Path | None
    tunnel_token_file: Path | None
    tunnel_metrics_port: int
    ffmpeg: str
    ffprobe: str
    ytdlp: str
    local_http_port: int | None = None

    @classmethod
    def load(cls, path: Path) -> Config:
        path = path.resolve()
        data = json.loads(path.read_text(encoding="utf-8-sig")) if path.is_file() else {}

        def local_path(value: str) -> Path:
            result = Path(value).expanduser()
            return (path.parent / result).resolve()

        project = local_path(data.get("project", "../mcp"))
        links = Path(os.environ.get("LOCALAPPDATA", str(Path.home()))) / "Microsoft" / "WinGet" / "Links"
        ffmpeg = data.get("ffmpeg") or executable("ffmpeg", (links / "ffmpeg.exe",))
        ffprobe = data.get("ffprobe") or executable("ffprobe", (links / "ffprobe.exe",))
        ytdlp = data.get("ytdlp") or executable("yt-dlp", (project / ".venv" / "Scripts" / "yt-dlp.exe",))
        cloudflared = data.get("cloudflared") or executable(
            "cloudflared", (Path(r"C:\Program Files (x86)\cloudflared\cloudflared.exe"),)
        )
        url = str(data.get("public_base_url", "https://video.example.com")).rstrip("/")
        parsed_url = urlsplit(url)
        if (
            parsed_url.scheme != "https" or not parsed_url.hostname or parsed_url.username is not None
            or parsed_url.path or parsed_url.query or parsed_url.fragment
        ):
            raise ValueError("public_base_url 须为无路径、用户名或查询参数的 HTTPS 地址。")
        port = int(data.get("port", 18765))
        metrics_port = int(data.get("tunnel_metrics_port", 19312))
        if port == metrics_port or not all(1024 <= item <= 65535 for item in (port, metrics_port)):
            raise ValueError("MCP 与 Tunnel metrics 须使用不同的 1024–65535 端口。")
        local_port = data.get("local_http_port")
        if local_port is not None:
            local_port = int(local_port)
            if not 1024 <= local_port <= 65535 or local_port in (port, metrics_port):
                raise ValueError("本地 MCP 端口须为 1024–65535，且与 MCP 和 Tunnel metrics 端口不同。")
        tunnel_name = str(data.get("tunnel_name", "vidinspect-local"))
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", tunnel_name):
            raise ValueError("隧道名称或 ID 格式无效。")
        tunnel_file = data.get("tunnel_config")
        token_file = data.get("tunnel_token_file")
        if tunnel_file and token_file:
            raise ValueError("隧道配置文件和 Token 文件只能选一种。")
        return cls(
            path, project, local_path(data.get("data_dir", "data")),
            local_path(data["python"]) if data.get("python") else project / ".venv" / "Scripts" / "python.exe",
            port, url, cloudflared,
            tunnel_name, local_path(tunnel_file) if tunnel_file else None,
            local_path(token_file) if token_file else None, metrics_port, ffmpeg, ffprobe, ytdlp, local_port,
        )

    @property
    def env_file(self) -> Path:
        return self.project / ".env"

    @property
    def local_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def child_environment(self) -> dict[str, str]:
        env = os.environ.copy()
        env["PYTHONIOENCODING"] = "utf-8"
        env["PYTHONDONTWRITEBYTECODE"] = "1"
        # Absolute locations are also available to descendants launched at Windows boot.
        for key, program in (("FFMPEG_BIN", self.ffmpeg), ("FFPROBE_BIN", self.ffprobe), ("YTDLP_BIN", self.ytdlp)):
            if Path(program).is_absolute():
                env[key] = program
        inferred_dirs = (Path(program).parent for program in (self.ffmpeg, self.ffprobe, self.ytdlp)
                         if Path(program).is_absolute())
        env["PATH"] = os.pathsep.join(dict.fromkeys([str(self.python.parent), *map(str, inferred_dirs),
                                                   env.get("PATH", "")]))
        return env

    def command(self, component: str) -> list[str]:
        if component == "mcp":
            args = [
                str(self.python), "-B", "-m", "video_mcp.server", "--transport", "streamable-http",
                "--host", "127.0.0.1", "--port", str(self.port), "--path", "/mcp",
                "--public-base-url", self.public_base_url, "--disable-local-files",
            ]
            if self.local_http_port is not None:
                args.extend(["--local-http-port", str(self.local_http_port)])
            return args
        if component != "tunnel":
            raise ValueError("未知的服务。")
        args = [self.cloudflared, "tunnel", "--metrics", f"127.0.0.1:{self.tunnel_metrics_port}"]
        if self.tunnel_config:
            if not self.tunnel_config.is_file():
                raise FileNotFoundError("现有 Cloudflare 配置文件不可读。")
            args.extend(["--config", str(self.tunnel_config)])
        args.append("run")
        if self.tunnel_token_file:
            if not self.tunnel_token_file.is_file():
                raise FileNotFoundError("现有 Cloudflare Token 文件不可读。")
            args.extend(["--token-file", str(self.tunnel_token_file)])
        else:
            args.append(self.tunnel_name)
        return args

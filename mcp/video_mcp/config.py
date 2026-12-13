"""Configuration and zero-dependency .env loader."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

DEFAULT_PROFILE_MODELS = {"free": "gemini-4-hydrogen", "paid": "gemini-4-hydrogen"}


def load_dotenv_file(env_path: Path, override: bool = False, *, apply: bool = True) -> dict[str, str]:
    """Parse a standard .env file without external dependencies."""
    loaded: dict[str, str] = {}
    if not env_path.is_file():
        return loaded

    for raw_line in env_path.read_text(encoding="utf-8-sig").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].strip()
        if "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        val = val.strip()
        if not key:
            continue
        if len(val) >= 2 and val[0] == val[-1] and val[0] in {"'", '"'}:
            val = val[1:-1]
        loaded[key] = val
        if apply and (override or key not in os.environ):
            os.environ[key] = val
    return loaded


def parse_bool_env(raw: str | None, *, default: bool = True) -> bool:
    if raw is None or not raw.strip():
        return default
    norm = raw.strip().lower()
    if norm in {"1", "true", "yes", "on"}:
        return True
    if norm in {"0", "false", "no", "off"}:
        return False
    return default


def parse_dir_list(raw_values: list[str] | str | None) -> tuple[Path, ...]:
    """Parse semicolon/comma/newline separated directory paths safely on Windows & POSIX."""
    if raw_values is None:
        return ()
    items = [raw_values] if isinstance(raw_values, str) else list(raw_values)
    dirs: list[Path] = []
    seen: set[Path] = set()
    for raw in items:
        for chunk in re.split(r"[;,\r\n]+", raw or ""):
            entry = chunk.strip()
            if not entry:
                continue
            resolved = Path(entry).expanduser().resolve(strict=False)
            if resolved not in seen:
                seen.add(resolved)
                dirs.append(resolved)
    return tuple(dirs)


VALID_DEFAULT_ENGINES = ("auto", "gemini", "local")
VALID_MEDIA_RESOLUTIONS = ("low", "medium", "high")
VALID_THINKING_LEVELS = ("auto", "minimal", "low", "medium", "high", "xhigh")
PROFILE_KEYS = {"free": "GEMINI_API_KEY_FREE", "paid": "GEMINI_API_KEY_PAID"}


def normalize_default_engine(raw: str | None, *, default: str = "auto") -> str:
    val = (raw or "").strip().lower()
    if not val:
        return default
    if val in VALID_DEFAULT_ENGINES:
        return val
    raise ValueError(f"Unsupported default_engine={raw!r}. Choose one of: {', '.join(VALID_DEFAULT_ENGINES)}.")


def normalize_media_resolution(raw: str | None, *, default: str = "medium") -> str:
    val = (raw or "").strip().lower()
    if not val:
        return default
    if val in VALID_MEDIA_RESOLUTIONS:
        return val
    raise ValueError(
        f"Unsupported media_resolution={raw!r}. Choose one of: {', '.join(VALID_MEDIA_RESOLUTIONS)}."
    )


def normalize_thinking_level(raw: str | None, *, default: str = "auto") -> str:
    val = (raw or "").strip().lower()
    if not val or val == "default":
        return default
    if val in VALID_THINKING_LEVELS:
        return val
    raise ValueError(
        f"Unsupported thinking_level={raw!r}. Choose one of: {', '.join(VALID_THINKING_LEVELS)}."
    )


@dataclass(frozen=True)
class Settings:
    gemini_video_model_free: str
    cache_dir: Path
    inline_char_limit: int | None
    ytdlp_cookies_from_browser: str
    ffmpeg_bin: str
    ffprobe_bin: str
    ytdlp_bin: str
    default_engine: str = "auto"
    media_resolution: str = "medium"
    thinking_level: str = "auto"
    allow_local_files: bool = True
    allowed_media_dirs: tuple[Path, ...] = ()
    http_auth_token: str = ""
    public_base_url: str = ""
    oauth_passcode: str = ""
    oauth_client_id: str = ""
    oauth_client_cred: str = ""
    expose_host_paths: bool = True
    gemini_env_files: tuple[Path, ...] = ()
    gemini_video_model_paid: str = DEFAULT_PROFILE_MODELS["paid"]
    oauth_client_redirect_uri: str = ""

    def gemini_keys(self) -> dict[str, str]:
        file_keys = {}
        for path in self.gemini_env_files:
            for name, value in load_dotenv_file(path, apply=False).items():
                if name in PROFILE_KEYS.values() and value.strip():
                    file_keys.setdefault(name, value.strip())
        return {profile: key for profile, variable in PROFILE_KEYS.items()
                if (key := os.environ.get(variable, "").strip() or file_keys.get(variable))}

    def with_security_overrides(
        self,
        *,
        allow_local_files: bool | None = None,
        allowed_media_dirs: tuple[Path, ...] | None = None,
        http_auth_token: str | None = None,
        public_base_url: str | None = None,
        oauth_passcode: str | None = None,
        oauth_client_id: str | None = None,
        oauth_client_cred: str | None = None,
        oauth_client_redirect_uri: str | None = None,
        expose_host_paths: bool | None = None,
        default_engine: str | None = None,
        media_resolution: str | None = None,
        thinking_level: str | None = None,
    ) -> "Settings":
        return replace(
            self,
            allow_local_files=self.allow_local_files if allow_local_files is None else allow_local_files,
            allowed_media_dirs=self.allowed_media_dirs if allowed_media_dirs is None else allowed_media_dirs,
            http_auth_token=self.http_auth_token if http_auth_token is None else http_auth_token,
            public_base_url=self.public_base_url if public_base_url is None else public_base_url,
            oauth_passcode=self.oauth_passcode if oauth_passcode is None else oauth_passcode,
            oauth_client_id=self.oauth_client_id if oauth_client_id is None else oauth_client_id,
            oauth_client_cred=self.oauth_client_cred if oauth_client_cred is None else oauth_client_cred,
            oauth_client_redirect_uri=(self.oauth_client_redirect_uri if oauth_client_redirect_uri is None
                                       else oauth_client_redirect_uri),
            expose_host_paths=self.expose_host_paths if expose_host_paths is None else expose_host_paths,
            default_engine=self.default_engine if default_engine is None else normalize_default_engine(default_engine),
            media_resolution=(
                self.media_resolution
                if media_resolution is None
                else normalize_media_resolution(media_resolution)
            ),
            thinking_level=(
                self.thinking_level
                if thinking_level is None
                else normalize_thinking_level(thinking_level)
            ),
        )

    @classmethod
    def from_env(cls, env_files: list[Path] | None = None) -> "Settings":
        candidates = env_files if env_files is not None else [Path.cwd() / ".env"]
        for path in candidates:
            for key, value in load_dotenv_file(path, apply=False).items():
                if key not in PROFILE_KEYS.values():
                    os.environ.setdefault(key, value)

        cache_raw = os.environ.get("VIDEO_MCP_CACHE_DIR", ".video_mcp_cache").strip() or ".video_mcp_cache"
        inline_value = os.environ.get("VIDEO_MCP_INLINE_CHAR_LIMIT", "").strip()
        inline_limit = int(inline_value) if inline_value.isdecimal() else None

        try:
            default_engine = normalize_default_engine(os.environ.get("VIDEO_MCP_DEFAULT_ENGINE", ""), default="auto")
        except ValueError:
            default_engine = "auto"
        try:
            media_resolution = normalize_media_resolution(os.environ.get("VIDEO_MCP_MEDIA_RESOLUTION", ""))
        except ValueError:
            media_resolution = "medium"
        try:
            thinking_level = normalize_thinking_level(
                os.environ.get("VIDEO_MCP_THINKING_LEVEL", ""), default="auto"
            )
        except ValueError:
            thinking_level = "auto"
        return cls(
            gemini_video_model_free=os.environ.get("GEMINI_VIDEO_MODEL_FREE", "").strip()
            or DEFAULT_PROFILE_MODELS["free"],
            gemini_video_model_paid=os.environ.get("GEMINI_VIDEO_MODEL_PAID", "").strip()
            or DEFAULT_PROFILE_MODELS["paid"],
            cache_dir=Path(cache_raw).expanduser().resolve(),
            inline_char_limit=inline_limit,
            ytdlp_cookies_from_browser=os.environ.get("YTDLP_COOKIES_FROM_BROWSER", "").strip(),
            ffmpeg_bin=os.environ.get("FFMPEG_BIN", "ffmpeg").strip() or "ffmpeg",
            ffprobe_bin=os.environ.get("FFPROBE_BIN", "ffprobe").strip() or "ffprobe",
            ytdlp_bin=os.environ.get("YTDLP_BIN", "yt-dlp").strip() or "yt-dlp",
            default_engine=default_engine,
            media_resolution=media_resolution,
            thinking_level=thinking_level,
            allow_local_files=parse_bool_env(os.environ.get("VIDEO_MCP_ALLOW_LOCAL_FILES"), default=True),
            allowed_media_dirs=parse_dir_list(os.environ.get("VIDEO_MCP_ALLOWED_MEDIA_DIRS", "")),
            http_auth_token=os.environ.get("VIDEO_MCP_AUTH_TOKEN", "").strip(),
            public_base_url=os.environ.get("VIDEO_MCP_PUBLIC_BASE_URL", "").strip().rstrip("/"),
            oauth_passcode=(
                os.environ.get("VIDEO_MCP_OAUTH_PASSCODE", "").strip()
                or os.environ.get("VIDEO_MCP_OAUTH_PASSWORD", "").strip()
            ),
            oauth_client_id=os.environ.get("VIDEO_MCP_OAUTH_CLIENT_ID", "").strip(),
            oauth_client_redirect_uri=os.environ.get("VIDEO_MCP_OAUTH_CLIENT_REDIRECT_URI", "").strip(),
            oauth_client_cred=os.environ.get("VIDEO_MCP_OAUTH_CLIENT_SECRET", "").strip(),
            gemini_env_files=tuple(path.resolve() for path in candidates),
        )

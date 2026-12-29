"""Configuration and zero-dependency .env loader."""

from __future__ import annotations

import os
import re
from dataclasses import dataclass, replace
from pathlib import Path

DEFAULT_PROFILE_MODELS = {"free": "gemini-4-hydrogen", "paid": "gemini-4-hydrogen"}


def use_project_settings() -> None:
    """Start a CLI or worker from its own project .env, not another installation's environment."""
    for key in list(os.environ):
        if key.startswith(("VIDEO_MCP_", "GEMINI_API_KEY_", "GEMINI_VIDEO_MODEL_")) or key == "YTDLP_COOKIES_FROM_BROWSER":
            del os.environ[key]


def dotenv_snapshot(path: Path) -> bytes | None:
    try:
        return path.read_bytes()
    except FileNotFoundError:
        return None


def load_dotenv_file(env_path: Path, override: bool = False, *, apply: bool = True) -> dict[str, str]:
    """Parse a standard .env file without external dependencies."""
    if not env_path.is_file():
        return {}
    loaded = {}
    for _, key, val in dotenv_entries(env_path.read_text(encoding="utf-8").splitlines()):
        loaded[key] = val
        if apply and (override or key not in os.environ):
            os.environ[key] = val
    return loaded


def environment_key(name: str) -> str:
    return name.upper() if os.name == "nt" else name


def apply_project_defaults(target, values):
    """Use the same name matching and first-set precedence in setup and at startup."""
    for name, value in values.items():
        key = environment_key(name)
        if key not in PROFILE_KEYS.values():
            target.setdefault(key, value)


def dotenv_entries(lines):
    """Return the original line index with each declaration so editors use the parser's decisions."""
    for index, raw_line in enumerate(lines):
        if index == 0:
            raw_line = raw_line.removeprefix("\ufeff")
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
        yield index, key, val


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


def project_profile_keys(paths):
    """Resolve only project declarations, without masking them with the process environment."""
    return profile_keys_from_values(load_dotenv_file(path, apply=False) for path in paths)


def profile_keys_from_values(sources):
    """Each file already keeps the last exact spelling. Use first nonempty environment name across files."""
    keys = {}
    for values in sources:
        for name, value in values.items():
            key = environment_key(name)
            if key in PROFILE_KEYS.values() and value.strip():
                keys.setdefault(key, value.strip())
    return keys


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
    public_bv_cache: bool = False

    def gemini_keys(self) -> dict[str, str]:
        file_keys = project_profile_keys(self.gemini_env_files)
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
            apply_project_defaults(os.environ, load_dotenv_file(path, apply=False))

        return cls.from_values(os.environ, candidates)

    @classmethod
    def from_values(cls, values, candidates) -> "Settings":
        """Resolve the same settings for an active process or a proposed installation."""
        cache_raw = values.get("VIDEO_MCP_CACHE_DIR", ".video_mcp_cache").strip() or ".video_mcp_cache"
        inline_value = values.get("VIDEO_MCP_INLINE_CHAR_LIMIT", "").strip()
        inline_limit = int(inline_value) if inline_value.isdecimal() else None

        try:
            default_engine = normalize_default_engine(values.get("VIDEO_MCP_DEFAULT_ENGINE", ""), default="auto")
        except ValueError:
            default_engine = "auto"
        try:
            media_resolution = normalize_media_resolution(values.get("VIDEO_MCP_MEDIA_RESOLUTION", ""))
        except ValueError:
            media_resolution = "medium"
        try:
            thinking_level = normalize_thinking_level(
                values.get("VIDEO_MCP_THINKING_LEVEL", ""), default="auto"
            )
        except ValueError:
            thinking_level = "auto"
        return cls(
            gemini_video_model_free=values.get("GEMINI_VIDEO_MODEL_FREE", "").strip()
            or DEFAULT_PROFILE_MODELS["free"],
            gemini_video_model_paid=values.get("GEMINI_VIDEO_MODEL_PAID", "").strip()
            or DEFAULT_PROFILE_MODELS["paid"],
            cache_dir=Path(cache_raw).expanduser().resolve(),
            inline_char_limit=inline_limit,
            ytdlp_cookies_from_browser=values.get("YTDLP_COOKIES_FROM_BROWSER", "").strip(),
            ffmpeg_bin=values.get("FFMPEG_BIN", "ffmpeg").strip() or "ffmpeg",
            ffprobe_bin=values.get("FFPROBE_BIN", "ffprobe").strip() or "ffprobe",
            ytdlp_bin=values.get("YTDLP_BIN", "yt-dlp").strip() or "yt-dlp",
            default_engine=default_engine,
            media_resolution=media_resolution,
            thinking_level=thinking_level,
            allow_local_files=parse_bool_env(values.get("VIDEO_MCP_ALLOW_LOCAL_FILES"), default=True),
            allowed_media_dirs=parse_dir_list(values.get("VIDEO_MCP_ALLOWED_MEDIA_DIRS", "")),
            http_auth_token=values.get("VIDEO_MCP_AUTH_TOKEN", "").strip(),
            public_base_url=values.get("VIDEO_MCP_PUBLIC_BASE_URL", "").strip().rstrip("/"),
            oauth_passcode=values.get("VIDEO_MCP_OAUTH_PASSCODE", "").strip(),
            oauth_client_id=values.get("VIDEO_MCP_OAUTH_CLIENT_ID", "").strip(),
            oauth_client_redirect_uri=values.get("VIDEO_MCP_OAUTH_CLIENT_REDIRECT_URI", "").strip(),
            oauth_client_cred=values.get("VIDEO_MCP_OAUTH_CLIENT_SECRET", "").strip(),
            gemini_env_files=tuple(path.resolve() for path in candidates),
        )

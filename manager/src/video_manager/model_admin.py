"""Desktop-only model administration and transactional credential updates."""

import os

from video_mcp.windows_config import ConfigWriteError, atomic_bytes, discard_exact, file_version

from .keys import normalize_api_key, parse_replacement
from .operations import OperationError


def save_profile_key(config, profile, key):
    from video_mcp.cache import file_lock
    from video_mcp.config import PROFILE_KEYS, project_profile_keys
    from video_mcp.gemini_profiles import Profile

    if profile not in PROFILE_KEYS:
        raise OperationError("请选择 Free 或 Paid Profile。")
    key = normalize_api_key(key)
    variable = PROFILE_KEYS[profile]
    override = os.environ.get(variable, "").strip()
    if override and override != key:
        raise OperationError(f"进程环境中的 {variable} 优先。请先取消覆盖，再保存项目密钥。")
    if any(os.environ.get(name, "").strip() == key for name in PROFILE_KEYS.values() if name != variable):
        raise OperationError("Free 和 Paid 需要两个独立项目的密钥。")

    path = config.env_file
    old = file_version(path)
    new = parse_replacement(old.data if old else b"", key, variable=variable)
    # Verify outside the write lock. The snapshot binds this edit across the Models API call.
    test_profile_key(Profile(profile, key))
    backups = config.project / ".manager-backups"
    try:
        with file_lock(backups / "dotenv.lock", timeout_sec=0):
            current = file_version(path)
            if current and current.data == new:
                return
            if current != old:
                raise OperationError(".env 已在验证期间更新。请刷新后再试。")
            if old is not None:
                backup = backups / "dotenv-previous.bak"
                atomic_bytes(backup, old.data, permissions_from=path)
                if backup.read_bytes() != old.data:
                    raise OperationError("回退副本发生变化，请刷新后再试。")
            try:
                saved = atomic_bytes(path, new, permissions_from=path if old else None, expected=old)
            except OSError:
                raise OperationError("无法保存 API Key，请检查项目配置文件及备份。") from None
            try:
                if project_profile_keys([path]).get(variable) != key:
                    raise OSError("Profile key read-back did not match.")
            except (OSError, UnicodeError):
                if old is not None:
                    atomic_bytes(path, old.data, permissions_from=backup, expected=saved)
                else:
                    discard_exact(path, saved)
                raise OperationError("无法保存 API Key，请检查项目配置文件及备份。") from None
    except ConfigWriteError as exc:
        raise OperationError(str(exc)) from None
    except TimeoutError:
        raise OperationError("另一个程序正在修改 .env。") from None


def test_profile_key(profile):
    from video_mcp.gemini_diagnostics import redact_error
    from video_mcp.gemini_profiles import client_for

    if profile is None:
        raise OperationError("这个 Profile 尚未配置。")
    try:
        with client_for(profile) as client:
            next(iter(client.models.list()), None)
    except Exception as exc:
        raise OperationError(redact_error(str(exc), profile.key) or type(exc).__name__) from None


def administer(config, operation, payload):
    from video_mcp.config import PROFILE_KEYS, Settings
    from video_mcp.gemini_diagnostics import redact_error
    from video_mcp.gemini_profiles import ProfileError, client_for, model_id
    from video_mcp.gemini_usage import Usage
    from video_mcp.service import VideoMCPService

    service = VideoMCPService(Settings.from_env())
    try:
        if operation == "model-policy":
            service.update_gemini_policy(payload["policy"])
        elif operation == "model-save-key":
            save_profile_key(config, payload["profile"], payload["key"])
        elif operation == "model-test-key":
            test_profile_key(service.gemini_admin().credentials.get(payload["profile"]))
            return {"state": f"{payload['profile'].title()} 密钥可读取模型列表，未验证生成权限或配额。",
                    "profile": payload["profile"]}
        elif operation == "model-check":
            profile = service.gemini_admin().credentials.get(payload["profile"])
            if profile is None:
                raise OperationError("这个 Profile 尚未配置。")
            model = model_id(payload["model"])
            try:
                with client_for(profile) as client:
                    client.models.get(model=model)
            except Exception as exc:
                raise OperationError(redact_error(str(exc), profile.key) or type(exc).__name__) from None
            return {"state": f"{profile.name.title()} · {model} 已查到模型信息，未验证调用权限或配额。"}
        elif operation == "model-default":
            profile = payload["profile"]
            if profile not in PROFILE_KEYS:
                raise OperationError("请选择 Free 或 Paid Profile。")
            service.update_runtime_preferences(
                profile_analysis={profile: {"gemini_video_model": model_id(payload["model"])}}
            )
        profiles = service.gemini_admin()
        prefs = profiles.preferences
        defaults = {name: prefs["profile_analysis"][name]["gemini_video_model"] for name in PROFILE_KEYS}
        return {**profiles.overview(), "usage": Usage(profiles.root).summary(profiles.policy),
                "default_models": defaults}
    except (ValueError, ProfileError) as exc:
        raise OperationError(str(exc)) from None

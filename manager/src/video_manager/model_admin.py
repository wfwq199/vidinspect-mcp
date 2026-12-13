"""Desktop-only model administration and transactional credential updates."""

import msvcrt

from .keys import atomic_bytes, normalize_api_key, parse_replacement
from .operations import OperationError


def save_profile_key(config, profile, key):
    from video_mcp.config import PROFILE_KEYS, load_dotenv_file
    from video_mcp.gemini_profiles import Profile

    if profile not in PROFILE_KEYS:
        raise OperationError("请选择 Free 或 Paid Profile。")
    key = normalize_api_key(key)
    # Verify the credential without generating billable content.
    test_profile_key(Profile(profile, key))
    path = config.env_file
    backups = config.project / ".manager-backups"
    backups.mkdir(parents=True, exist_ok=True)
    with (backups / "dotenv.lock").open("a+b") as lock:
        lock.seek(0)
        try:
            msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            raise OperationError("另一个 Manager 正在修改 .env。") from exc
        existed = path.exists()
        variable = PROFILE_KEYS[profile]
        old = path.read_bytes() if existed else b""
        new = parse_replacement(old, key, variable=variable)
        if existed:
            current = load_dotenv_file(path, apply=False)
            other = next(name for name in PROFILE_KEYS.values() if name != variable)
            if current.get(other) == key:
                raise OperationError("Free 和 Paid 需要两个独立项目的密钥。")
            if old == new:
                return
            backup = backups / "dotenv-previous.bak"
            atomic_bytes(backup, old, permissions_from=path)
            if backup.read_bytes() != old or path.read_bytes() != old:
                raise OperationError(".env 或回退副本发生变化，请刷新后再试。")
        try:
            atomic_bytes(path, new, permissions_from=path if existed else None)
            if load_dotenv_file(path, apply=False).get(variable) != key:
                raise OSError("Profile key read-back did not match.")
        except (OSError, UnicodeError):
            if path.is_file() and path.read_bytes() == new:
                if existed:
                    atomic_bytes(path, old, permissions_from=backup)
                else:
                    path.unlink()
            raise OperationError("无法保存 API Key；请检查项目配置文件及备份。") from None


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

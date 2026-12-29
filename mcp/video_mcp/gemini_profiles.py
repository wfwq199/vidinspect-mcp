"""Independent Gemini Profiles and model availability, kept beside runtime preferences."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
import math
from pathlib import Path
import re

from .config import PROFILE_KEYS

BUILTIN_MODELS = (
    "gemini-3.1-flash-lite", "gemini-3.5-flash-lite", "gemini-3.8-flash",
    "gemini-4-hydrogen", "gemini-4-neon", "gemini-4-carbon",
)
DEFAULT_POLICY = {
    "default_api_profile": "free",
    "free_enabled": True, "paid_enabled": False, "daily_usd": 0, "monthly_usd": 0,
    "disabled_models": [], "custom_models": [],
}


class ProfileError(RuntimeError):
    pass


class PaidAuthorizationRequired(ProfileError):
    pass


class ModelOverrideAuthorizationRequired(ProfileError):
    pass


def model_id(value):
    value = value.strip().removeprefix("models/") if isinstance(value, str) else ""
    if value.lower() in {"auto", "default"} or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]*", value):
        raise ValueError("Specify a concrete Gemini model ID or omit the model to use the Profile default.")
    return value


def normalize_policy(raw):
    if not isinstance(raw, dict):
        raise ValueError("API policy must be a JSON object.")
    policy = {**DEFAULT_POLICY, **{key: raw[key] for key in DEFAULT_POLICY.keys() & raw.keys()}}
    if policy["default_api_profile"] not in PROFILE_KEYS:
        raise ValueError("default_api_profile must be 'free' or 'paid'.")
    for name in ("free_enabled", "paid_enabled"):
        if not isinstance(policy[name], bool):
            raise ValueError(f"{name} must be a boolean.")
    for name in ("daily_usd", "monthly_usd"):
        if policy["paid_enabled"] and name not in raw:
            raise ValueError(f"Paid budget unverified: specify {name} explicitly (0 disables the threshold).")
        if isinstance(policy[name], bool) or policy[name] is None:
            raise ValueError(f"Invalid {name} budget.")
        value = float(policy[name])
        if value < 0 or not math.isfinite(value):
            raise ValueError("Budgets must be finite and non-negative.")
        policy[name] = value
    for name in ("disabled_models", "custom_models"):
        if not isinstance(policy[name], list):
            raise ValueError(f"{name} must be a list of model IDs.")
        policy[name] = list(dict.fromkeys(model_id(value) for value in policy[name]))
    return policy


def atomic_json(path: Path, payload: dict):
    temp = path.with_suffix(".json.tmp")
    try:
        temp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        temp.replace(path)
    except OSError:
        temp.unlink(missing_ok=True)
        raise


@dataclass(frozen=True)
class Profile:
    name: str
    key: str = field(repr=False)

def quota_exhausted(exc):
    from .gemini_diagnostics import is_transport_error
    if is_transport_error(exc):
        return False
    code = getattr(exc, "code", None)
    return code == 429 or (code is None and getattr(exc, "status", None) == "RESOURCE_EXHAUSTED")


def client_for(profile):
    from google import genai
    from google.genai import types

    return genai.Client(api_key=profile.key, vertexai=False,
                        http_options=types.HttpOptions(retry_options=types.HttpRetryOptions(attempts=1)))


class GeminiProfiles:
    def __init__(self, settings, preferences_path: Path):
        from .analysis_preferences import read_preferences_file, runtime_preferences

        self.settings = settings
        self.path = preferences_path
        self.root = preferences_path.parent
        raw, self.policy = read_preferences_file(preferences_path)
        self.preferences = runtime_preferences(preferences_path, settings, raw)
        self.credentials = {name: Profile(name, key) for name, key in settings.gemini_keys().items()}
        free, paid = (self.credentials.get(name) for name in ("free", "paid"))
        self.duplicate_keys = bool(free and paid and free.key == paid.key)

    def active(self):
        if self.duplicate_keys:
            raise ProfileError("Free and Paid Profiles require distinct credentials from distinct projects.")
        return [profile for name, profile in self.credentials.items() if self.policy[f"{name}_enabled"]]

    def select(self, api_profile=None):
        active = {profile.name: profile for profile in self.active()}
        if api_profile is not None:
            return active.get(api_profile)
        if self.policy["default_api_profile"] == "paid" or ("free" not in active and "paid" in active):
            raise PaidAuthorizationRequired("Paid analysis requires explicit authorization for this request.")
        return active.get("free")

    def overview(self):
        models = sorted(set(BUILTIN_MODELS) | set(self.policy["custom_models"]))
        return {
            "policy": self.policy, "duplicate_keys": self.duplicate_keys,
            "profiles": {name: name in self.credentials for name in PROFILE_KEYS},
            "models": [{"model_id": model, "enabled": model not in self.policy["disabled_models"]} for model in models],
        }

    def analysis_environment(self, prefs, active):
        from .analysis_preferences import PROFILE_ANALYSIS_FIELDS, resolve_analysis

        active_names = {profile.name for profile in active}
        result = {
            "default_api_profile": self.policy["default_api_profile"],
            "paid_requires_explicit_authorization": True,
            "profiles": {},
        }
        for name in PROFILE_KEYS:
            profile = self.credentials.get(name)
            defaults = resolve_analysis({**prefs, **prefs["profile_analysis"][name]}, {}, "gemini")
            result["profiles"][name] = {
                "enabled": self.policy[f"{name}_enabled"], "configured": profile is not None,
                "allowed_by_manager_policy": name in active_names,
                "api_surface": "developer" if profile else "unknown",
                "defaults": {field: defaults[field] for field in PROFILE_ANALYSIS_FIELDS},
            }
        return result

    def current_policy(self, profile, model):
        """Refresh only authorization. Defaults and the selected Profile belong to the request."""
        from .analysis_preferences import read_policy_file

        _, policy = read_policy_file(self.path)
        if not policy[f"{profile}_enabled"]:
            raise ProfileError(f"{profile.title()} Profile is unavailable under the current Manager policy.")
        self.require_enabled_model(model, policy)
        keys = self.settings.gemini_keys()
        if keys.get(profile) != self.credentials[profile].key or len(set(keys.values())) != len(keys):
            raise ProfileError(f"{profile.title()} Profile credentials changed or are no longer distinct.")
        return policy

    def require_enabled_model(self, model, policy=None):
        model = model_id(model)
        if model in (policy or self.policy)["disabled_models"]:
            raise ProfileError(f"Gemini model {model} is disabled.")
        return model

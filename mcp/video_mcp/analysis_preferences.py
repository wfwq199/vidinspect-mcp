"""Runtime analysis defaults shared by every frontend."""

from __future__ import annotations

import json

from .cache import file_lock
from .config import PROFILE_KEYS, normalize_default_engine, normalize_media_resolution, normalize_thinking_level
from .engines import normalize_video_fps
from .gemini_profiles import ProfileError, atomic_json, model_id, normalize_policy

ANALYSIS_FIELDS = ("video_fps", "media_resolution", "adaptive_sampling", "segment_duration_sec", "thinking_level")
PROFILE_ANALYSIS_FIELDS = ("gemini_video_model", "thinking_level", "video_fps", "media_resolution",
                           "adaptive_sampling", "segment_duration_sec")
PREFERENCE_FIELDS = (*ANALYSIS_FIELDS, "detail", "default_engine", "profile_analysis", "gemini_profiles")


def builtin_preferences(settings):
    return {
        "default_engine": settings.default_engine, "detail": "balanced",
        "video_fps": 1.0, "media_resolution": settings.media_resolution, "adaptive_sampling": False,
        "segment_duration_sec": 120,
        "thinking_level": settings.thinking_level,
        "profile_analysis": {},
    }


def normalize_field(name, value):
    if name == "default_engine":
        return normalize_default_engine(value)
    if name == "media_resolution":
        return normalize_media_resolution(value)
    if name == "thinking_level":
        return normalize_thinking_level(value)
    if name == "gemini_video_model":
        return model_id(value)
    if name == "gemini_profiles":
        return normalize_policy(value)
    if name == "profile_analysis":
        if not isinstance(value, dict) or any(not isinstance(fields, dict) for fields in value.values()):
            raise ValueError("Profile analysis settings must be objects keyed by Profile.")
        return {profile: {key: normalize_field(key, settings[key]) for key in PROFILE_ANALYSIS_FIELDS
                          if key in settings and settings[key] not in (None, "")}
                for profile, settings in value.items() if profile in PROFILE_KEYS}
    if name == "detail" and value not in {"low", "balanced", "high"}:
        raise ValueError("detail must be one of 'low', 'balanced', 'high'.")
    if name == "adaptive_sampling":
        if not isinstance(value, bool):
            raise ValueError("adaptive_sampling must be a boolean.")
    elif name == "video_fps":
        value = normalize_video_fps(value)
    elif name == "segment_duration_sec":
        try:
            seconds = int(value)
        except (ValueError, TypeError, OverflowError):
            raise ValueError("segment_duration_sec must be a positive integer in seconds.") from None
        if isinstance(value, bool) or seconds <= 0 or (not isinstance(value, str) and seconds != value):
            raise ValueError("segment_duration_sec must be a positive integer in seconds.")
        return seconds
    return value


class PreferencesError(ProfileError, ValueError):
    """The invalid value may contain credentials. Report only its location and type."""


def read_policy_file(path):
    field = "JSON"
    try:
        raw = json.loads(path.read_text(encoding="utf-8-sig"))
        if not isinstance(raw, dict):
            raise TypeError
        field = "gemini_profiles"
        return raw, normalize_policy(raw.get(field, {}))
    except FileNotFoundError:
        return {}, normalize_policy({})
    except (OSError, ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise PreferencesError(f"Cannot verify {path} [{field}] ({type(exc).__name__}).") from None


def read_preferences_file(path):
    raw, policy = read_policy_file(path)
    try:
        for field in PREFERENCE_FIELDS:
            if field == "gemini_profiles" or field not in raw:
                continue
            if field != "profile_analysis":
                raw[field] = normalize_field(field, raw[field])
                continue
            profiles = raw[field]
            if not isinstance(profiles, dict):
                raise TypeError
            for name in PROFILE_KEYS.keys() & profiles.keys():
                field = f"profile_analysis.{name}"
                values = profiles[name]
                if not isinstance(values, dict):
                    raise TypeError
                for key in PROFILE_ANALYSIS_FIELDS:
                    if key not in values:
                        continue
                    field = f"profile_analysis.{name}.{key}"
                    values[key] = normalize_field(key, values[key])
        return raw, policy
    except (ValueError, TypeError, AttributeError, OverflowError) as exc:
        raise PreferencesError(f"Cannot verify {path} [{field}] ({type(exc).__name__}).") from None


def runtime_preferences(path, settings, raw=None):
    if raw is None:
        raw, _ = read_preferences_file(path)
    values = builtin_preferences(settings)
    active = bool(values.keys() & raw.keys())
    values.update({k: raw[k] for k in values.keys() & raw.keys() if k != "profile_analysis"})
    for name in PROFILE_KEYS:
        stored = raw.get("profile_analysis", {}).get(name, {})
        defaults = {key: stored[key] for key in PROFILE_ANALYSIS_FIELDS if key in stored}
        defaults.setdefault("gemini_video_model", model_id(getattr(settings, f"gemini_video_model_{name}")))
        values["profile_analysis"][name] = defaults
    return {**values, "override_active": active}


def update_preferences(path, settings, changes, *, reset=False):
    path.parent.mkdir(parents=True, exist_ok=True)
    with file_lock(path.with_suffix(".os-lock")):
        raw, _ = read_preferences_file(path)
        if reset:
            raw = {key: value for key, value in raw.items()
                   if key not in (*ANALYSIS_FIELDS, "detail", "profile_analysis")}
        if changes.get("profile_analysis") is not None:
            profile_changes = changes["profile_analysis"]
            profiles = normalize_field("profile_analysis", profile_changes)
            current = raw.get("profile_analysis", {})
            for name, defaults in profiles.items():
                changed = profile_changes[name]
                retained = {key: value for key, value in current.get(name, {}).items()
                            if key not in changed}
                current[name] = {**retained, **defaults}
            raw["profile_analysis"] = current
        raw.update({
            key: normalize_field(key, value) for key, value in changes.items()
            if key in PREFERENCE_FIELDS and key != "profile_analysis" and value is not None and value != ""
        })
        atomic_json(path, raw)
    return runtime_preferences(path, settings, raw)


def resolve_analysis(prefs, requested, engine):
    resolved = {key: prefs[key] for key in ANALYSIS_FIELDS}
    resolved.update({key: value for key, value in requested.items() if key in ANALYSIS_FIELDS})
    for key in ("media_resolution", "thinking_level"):
        resolved[key] = normalize_field(key, resolved[key])
    if engine == "local":
        resolved["detail"] = normalize_field("detail", requested.get("detail", prefs["detail"]))
    if not isinstance(resolved["adaptive_sampling"], bool):
        raise ValueError("adaptive_sampling must be a boolean.")
    resolved["segment_duration_sec"] = (
        normalize_field("segment_duration_sec", resolved["segment_duration_sec"])
        if resolved["adaptive_sampling"] else None
    )
    resolved["analysis_method"] = "fixed_segments" if resolved["adaptive_sampling"] else (
        "native" if engine == "gemini" else "local"
    )
    resolved["video_fps"] = (normalize_video_fps(resolved["video_fps"]) or 1.0) if engine == "gemini" else None
    resolved["gemini_video_model"] = (
        model_id(requested.get("gemini_video_model", prefs["gemini_video_model"])) if engine == "gemini" else None
    )
    resolved["thinking_level"] = resolved["thinking_level"] if engine == "gemini" else None
    if engine != "gemini" and resolved["adaptive_sampling"]:
        raise ValueError("Fixed video segmentation requires the Gemini engine.")
    return resolved

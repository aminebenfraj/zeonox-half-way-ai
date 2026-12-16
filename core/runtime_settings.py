"""Small, process-safe runtime settings shared by the dashboard and bots.

The dashboard and bot workers are separate processes, so these operator choices
live in one local JSON file instead of process memory. Reads are intentionally
cheap and defensive: a missing/corrupt file always falls back to the current
production behaviour.
"""

from __future__ import annotations

import json
import os
import threading
from copy import copy
from pathlib import Path


SETTINGS_PATH = Path(__file__).resolve().parent.parent / ".runtime_settings.json"

DEFAULT_SETTINGS = {
    # Current behaviour: 10/10 auto-sends; anything else waits for a person.
    "auto_mode_policy": "judge_manual_fallback",
    # Current behaviour: manual approval cards receive a Judge score.
    "manual_judge_policy": "enabled",
    # Current behaviour on Justlo/Linduu/Gnoxx.
    "fc_contact_policy": "skip",
    # Current behaviour: launcher consoles and Chrome windows are visible.
    "runtime_visibility": "visible",
    # Current behaviour: wait a human-like random 15–20 seconds after paste.
    "send_delay_mode": "random",
    "send_delay_seconds": 15,
    "send_delay_random_min": 15,
    "send_delay_random_max": 20,
}

SETTING_OPTIONS = {
    "auto_mode_policy": {
        "judge_manual_fallback",
        "judge_always_manual",
        "judge_regenerate",
        "direct",
    },
    "manual_judge_policy": {"enabled", "disabled"},
    "fc_contact_policy": {"skip", "answer"},
    "runtime_visibility": {"visible", "background"},
    "send_delay_mode": {"random", "fixed"},
}

_write_lock = threading.Lock()

BOT_SETTINGS_KEYS = frozenset(DEFAULT_SETTINGS) - {"runtime_visibility"}
BOT_WORKSPACE_KEYS = ("chameleon_chat", "chameleon_workspace_tab")
BOT_SETTINGS_PLATFORMS = frozenset({
    "justlo", "linduu", "linduu_us", "gnoxx", "justlo_fr", "justlo_us", "justlo_uk",
})


def _validated(raw: object) -> dict[str, object]:
    result = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return result
    for key, allowed in SETTING_OPTIONS.items():
        value = raw.get(key)
        if isinstance(value, str) and value in allowed:
            result[key] = value
    for key in ("send_delay_seconds", "send_delay_random_min", "send_delay_random_max"):
        number = raw.get(key)
        if isinstance(number, bool):
            continue
        try:
            number = int(number)
        except (TypeError, ValueError):
            continue
        if 0 <= number <= 300:
            result[key] = number
    if result["send_delay_random_min"] > result["send_delay_random_max"]:
        result["send_delay_random_min"] = DEFAULT_SETTINGS["send_delay_random_min"]
        result["send_delay_random_max"] = DEFAULT_SETTINGS["send_delay_random_max"]
    return result


def _read_settings() -> dict:
    try:
        raw = json.loads(SETTINGS_PATH.read_text(encoding="utf-8"))
        return raw if isinstance(raw, dict) else {}
    except (OSError, ValueError, TypeError):
        return {}


def _bot_overrides(raw: dict, slug: str) -> dict:
    bots = raw.get("bots")
    values = bots.get(slug) if isinstance(bots, dict) else None
    return values if isinstance(values, dict) else {}


def _settings_slug(platform: str) -> str:
    return platform.strip().lower().replace(" ", "_")


def get_runtime_settings(platform: str = "") -> dict[str, object]:
    raw = _read_settings()
    overrides = _bot_overrides(raw, _settings_slug(platform))
    return _validated({**raw, **{key: overrides[key] for key in BOT_SETTINGS_KEYS if key in overrides}})


def get_bot_workspace(config) -> dict[str, str]:
    overrides = _bot_overrides(_read_settings(), _settings_slug(config.platform))
    return {
        key: value.strip() if isinstance(value := overrides.get(key), str) and value.strip()
        else getattr(config, key)
        for key in BOT_WORKSPACE_KEYS
    }


def apply_bot_workspace(config):
    if _settings_slug(config.platform) not in BOT_SETTINGS_PLATFORMS:
        return config
    resolved = copy(config)
    for key, value in get_bot_workspace(config).items():
        setattr(resolved, key, value)
    return resolved


def _save_settings(current: dict) -> None:
    temporary = SETTINGS_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(current, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.replace(temporary, SETTINGS_PATH)


def _validate_changes(changes: dict) -> dict:
    changes = dict(changes)
    number_keys = {
        "send_delay_seconds",
        "send_delay_random_min",
        "send_delay_random_max",
    }
    unknown = set(changes) - (set(SETTING_OPTIONS) | number_keys)
    if unknown:
        raise ValueError(f"Unknown setting: {sorted(unknown)[0]}")
    for key, value in changes.items():
        if key in number_keys:
            if not (type(value) is int or isinstance(value, str) and value.isdecimal()):
                raise ValueError("Send delays must be whole numbers of seconds")
            value = int(value)
            if not 0 <= value <= 300:
                raise ValueError("Send delays must be between 0 and 300 seconds")
            changes[key] = value
        elif not isinstance(value, str) or value not in SETTING_OPTIONS[key]:
            raise ValueError(f"Invalid value for {key}")
    return changes


def update_runtime_settings(changes: dict) -> dict[str, object]:
    changes = _validate_changes(changes)
    with _write_lock:
        raw = _read_settings()
        current = _validated(raw)
        current.update(changes)
        if current["send_delay_random_min"] > current["send_delay_random_max"]:
            raise ValueError("Random minimum delay cannot be greater than the maximum")
        _save_settings({**raw, **current})
    return current


def update_bot_settings(slug: str, changes: dict | None) -> None:
    if slug not in BOT_SETTINGS_PLATFORMS:
        raise ValueError("Unknown bot settings")
    with _write_lock:
        raw = _read_settings()
        bots = raw.get("bots")
        bots = dict(bots) if isinstance(bots, dict) else {}
        if changes is None:
            bots.pop(slug, None)
        else:
            workspace = {key: changes[key] for key in BOT_WORKSPACE_KEYS if key in changes}
            for key, value in workspace.items():
                if not isinstance(value, str) or not value.strip() or len(value) > 150 or any(c in value for c in "\r\n\0"):
                    raise ValueError(f"Enter a valid {key.replace('_', ' ')}")
                workspace[key] = value.strip()
            policy = _validate_changes({key: value for key, value in changes.items() if key not in workspace})
            if policy.keys() - BOT_SETTINGS_KEYS:
                raise ValueError("Runtime visibility is shared by the launcher")
            previous = _bot_overrides(raw, slug)
            effective = {**_validated(raw), **previous, **policy}
            low, high = "send_delay_random_min", "send_delay_random_max"
            if effective[low] > effective[high]:
                raise ValueError("Random minimum delay cannot be greater than the maximum")
            if low in policy or high in policy:
                policy.update({low: effective[low], high: effective[high]})
            bots[slug] = {**previous, **policy, **workspace}
        _save_settings({**raw, "bots": bots})


def get_send_delay_seconds() -> int:
    """Compatibility export; bot modules use ``core.send_delay`` directly."""
    from core.send_delay import get_send_delay_seconds as resolve

    return resolve()

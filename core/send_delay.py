"""Resolve the live message send delay for a bot."""

from __future__ import annotations

import random
from core.runtime_settings import get_runtime_settings


def get_send_delay_seconds(platform: str = "") -> int:
    settings = get_runtime_settings(platform)
    if settings["send_delay_mode"] == "fixed":
        return settings["send_delay_seconds"]
    return random.randint(settings["send_delay_random_min"], settings["send_delay_random_max"])

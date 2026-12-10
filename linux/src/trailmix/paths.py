"""XDG locations. Functions of the environment, resolved at call time."""

import os
from pathlib import Path


def _xdg(var: str, fallback: str) -> Path:
    value = os.environ.get(var)
    return Path(value) if value else Path.home() / fallback


def config_file() -> Path:
    return _xdg("XDG_CONFIG_HOME", ".config") / "trailmix" / "config.json"


def state_dir() -> Path:
    return _xdg("XDG_STATE_HOME", ".local/state") / "trailmix"


def log_file() -> Path:
    return state_dir() / "trailmix.log"


def lock_file() -> Path:
    return state_dir() / "recording.lock"


def model_cache_dir() -> Path:
    return _xdg("XDG_CACHE_HOME", ".cache") / "trailmix" / "models"


def default_recordings_dir() -> Path:
    return Path.home() / "Trailmix"

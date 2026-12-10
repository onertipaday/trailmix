"""Config at ~/.config/trailmix/config.json.

`from_dict` is pure and validates; `load`/`save` are the I/O edges. Menu
changes go through `patched`, which rewrites only the keys it is given so any
hand-edited keys survive.
"""

import copy
import json
import os
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from trailmix import paths

# Multilingual (Italian included). fp32 over int8: on a real Italian call int8
# dropped 7-9% of the words fp32 kept; fp32 costs ~2.5 GB vs ~0.67 GB on disk
# and ~20% more CPU time (README, Config).
DEFAULT_MODEL = "nemo-parakeet-tdt-0.6b-v3"
DEFAULT_QUANTIZATION = "fp32"
ECHO_MODES = ("auto", "on", "off")  # config.json: "auto", true or false


@dataclass(frozen=True)
class Config:
    recordings_dir: Path
    computer_audio: bool = True
    microphone: bool = True
    mic_source: str | None = None  # PulseAudio/PipeWire source name; None = default
    system_sink: str | None = None  # sink whose monitor is "computer audio"; None = default
    transcription_enabled: bool = True
    drop_fillers: bool = True  # transcript.drop_fillers
    model: str = DEFAULT_MODEL
    quantization: str | None = None  # None = full precision (fp32), else e.g. "int8"
    providers: tuple[str, ...] = ("CPUExecutionProvider",)
    echo_cancellation: str = "auto"  # one of ECHO_MODES
    video: bool = False  # capture.mode == "screen": record a monitor or window too
    fps: int = 30
    codec: str = "hevc"
    keep_raw_video: bool = False  # capture.keep_raw_video: keep video.mkv after mixed.mp4 is verified
    max_recording_hours: float = 8.0
    stop_after_silence_minutes: float = 10.0  # 0 = off; see silence.py
    on_stop: str | None = None
    raw: Mapping[str, Any] = field(default_factory=dict, compare=False, repr=False)


class ConfigError(ValueError):
    pass


def _get(d: Mapping[str, Any], dotted: str, kind: type | tuple[type, ...], default: Any) -> Any:
    node: Any = d
    for part in dotted.split("."):
        if not isinstance(node, Mapping) or part not in node:
            return default
        node = node[part]
    if node is None:
        return default
    # bool is a subclass of int in Python; `"fps": true` must not pass as a number.
    is_stray_bool = isinstance(node, bool) and bool not in _as_tuple(kind)
    if not isinstance(node, kind) or is_stray_bool:
        raise ConfigError(f"config key {dotted!r}: expected {_name(kind)}, got {node!r}")
    return node


def _as_tuple(kind: type | tuple[type, ...]) -> tuple[type, ...]:
    return kind if isinstance(kind, tuple) else (kind,)


def _name(kind: type | tuple[type, ...]) -> str:
    return " or ".join(k.__name__ for k in _as_tuple(kind))


def from_dict(d: Mapping[str, Any]) -> Config:
    if not isinstance(d, Mapping):
        raise ConfigError("config must be a JSON object")
    rec = _get(d, "recordings_dir", str, None)
    hours = _get(d, "max_recording_hours", (int, float), 8)
    if hours < 0:
        raise ConfigError("config key 'max_recording_hours': must be >= 0 (0 removes the cap)")
    quiet_min = _get(d, "stop_after_silence_minutes", (int, float), 10)
    if quiet_min < 0:
        raise ConfigError("config key 'stop_after_silence_minutes': must be >= 0 (0 turns it off)")
    engine = _get(d, "transcription.engine", str, "parakeet")
    if engine != "parakeet":
        raise ConfigError(f"config key 'transcription.engine': only 'parakeet' is supported, got {engine!r}")
    providers = _get(d, "transcription.providers", list, ["CPUExecutionProvider"])
    quantization = _get(d, "transcription.quantization", str, DEFAULT_QUANTIZATION)
    mode = _get(d, "capture.mode", str, "none")
    if mode not in ("none", "screen"):
        raise ConfigError(f"config key 'capture.mode': 'none' or 'screen', got {mode!r}")
    fps = _get(d, "capture.fps", int, 30)
    if not 1 <= fps <= 60:
        raise ConfigError(f"config key 'capture.fps': 1-60, got {fps}")
    echo_mode = _echo_mode(_get(d, "echo_cancellation", (bool, str), "auto"))
    codec = _get(d, "capture.codec", str, "hevc")
    if codec not in ("hevc", "h264"):
        raise ConfigError(f"config key 'capture.codec': 'hevc' or 'h264', got {codec!r}")
    return Config(
        recordings_dir=Path(rec).expanduser() if rec else paths.default_recordings_dir(),
        computer_audio=_get(d, "sources.computer_audio", bool, True),
        microphone=_get(d, "sources.microphone", bool, True),
        mic_source=_get(d, "audio.mic_source", str, None),
        system_sink=_get(d, "audio.system_sink", str, None),
        transcription_enabled=_get(d, "transcription.enabled", bool, True),
        drop_fillers=_get(d, "transcription.drop_fillers", bool, True),
        model=_get(d, "transcription.model", str, DEFAULT_MODEL),
        quantization=None if quantization == "fp32" else quantization,
        providers=tuple(str(p) for p in providers),
        echo_cancellation=echo_mode,
        video=mode == "screen",
        fps=fps,
        codec=codec,
        keep_raw_video=_get(d, "capture.keep_raw_video", bool, False),
        max_recording_hours=float(hours),
        stop_after_silence_minutes=float(quiet_min),
        on_stop=_get(d, "on_stop", str, None),
        raw=copy.deepcopy(dict(d)),
    )


def _echo_mode(value: bool | str) -> str:
    if isinstance(value, bool):
        return "on" if value else "off"
    if value != "auto":
        raise ConfigError(f"config key 'echo_cancellation': \"auto\", true or false, got {value!r}")
    return value


def echo_config_value(mode: str) -> bool | str:
    """How a mode is written back to config.json."""
    values: dict[str, bool | str] = {"auto": "auto", "on": True, "off": False}
    return values[mode]


def patched(raw: Mapping[str, Any], updates: Mapping[str, Any]) -> dict[str, Any]:
    """Return a copy of `raw` with dotted keys set, e.g. {"sources.microphone": False}."""
    out = copy.deepcopy(dict(raw))
    for dotted, value in updates.items():
        node = out
        *parents, leaf = dotted.split(".")
        for p in parents:
            child = node.get(p)
            node[p] = child = dict(child) if isinstance(child, Mapping) else {}
            node = child
        node[leaf] = value
    return out


def load(path: Path | None = None) -> Config:
    path = path or paths.config_file()
    if not path.exists():
        return from_dict({})
    try:
        data = json.loads(path.read_text())
    except json.JSONDecodeError as e:
        raise ConfigError(f"{path}: not valid JSON ({e})") from e
    try:
        return from_dict(data)
    except ConfigError as e:
        raise ConfigError(f"{path}: {e}") from e


def save(raw: Mapping[str, Any], path: Path | None = None) -> Config:
    """Validate, then write atomically. Returns the parsed config."""
    path = path or paths.config_file()
    cfg = from_dict(raw)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(raw, indent=2) + "\n")
    os.replace(tmp, path)
    return cfg

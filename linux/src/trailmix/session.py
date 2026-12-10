"""Session folder layout, meta.json, and what state a folder on disk is in.

The filesystem is the queue, as upstream: a session with meta.json but no
transcript.json is pending; one with audio but no meta.json never stopped
cleanly and is recovered.
"""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import Enum
from pathlib import Path
from typing import Any

from trailmix import duration

MIC = "mic.ogg"
SYSTEM = "system.ogg"
TRACK_FILES = {"mic": MIC, "system": SYSTEM}
MIXED_AUDIO = "mixed.m4a"
MIX_TEMP = "mix.tmp.m4a"
META = "meta.json"
TRANSCRIPT = "transcript.json"
READABLE_TRANSCRIPT = "transcript.md.txt"
SUBTITLES = "mixed.srt"  # same name as mixed.mp4/m4a: players load it with them
TRANSCRIPT_LOG = "transcript.log"
CAPTURE_LOG = "capture.log"
VIDEO = "video.mkv"
VIDEO_LOG = "video.log"
MIXED_VIDEO = "mixed.mp4"
ALL_FILES = {**TRACK_FILES, "video": VIDEO}
VIDEO_TEMP = "mixed.tmp.mp4"

NAME_FORMAT = "%Y.%m.%d-%H%M"
_NAME_RE = re.compile(r"^\d{4}\.\d{2}\.\d{2}-\d{4}(-\d+)?$")


def session_name(start: datetime, taken: set[str]) -> str:
    """`2026.11.30-1415`, with `-2`, `-3`... if that minute already has a session."""
    base = start.strftime(NAME_FORMAT)
    if base not in taken:
        return base
    n = 2
    while f"{base}-{n}" in taken:
        n += 1
    return f"{base}-{n}"


def is_session_name(name: str) -> bool:
    return bool(_NAME_RE.match(name))


@dataclass(frozen=True)
class Meta:
    started: datetime
    ended: datetime
    files: dict[str, str]  # track -> filename
    start_offset_ms: dict[str, int]
    sources: dict[str, bool]
    recovered: bool = False

    @property
    def duration_seconds(self) -> int:
        return int((self.ended - self.started).total_seconds())

    def to_dict(self) -> dict[str, Any]:
        d: dict[str, Any] = {
            "started": self.started.isoformat(timespec="seconds"),
            "ended": self.ended.isoformat(timespec="seconds"),
            "duration_seconds": self.duration_seconds,
            "files": dict(self.files),
            "start_offset_ms": dict(self.start_offset_ms),
            "sources": dict(self.sources),
        }
        if self.recovered:
            d["recovered"] = True
        return d


def meta_from_dict(d: dict[str, Any]) -> Meta:
    try:
        return Meta(
            started=datetime.fromisoformat(d["started"]),
            ended=datetime.fromisoformat(d["ended"]),
            files={str(k): str(v) for k, v in d["files"].items()},
            start_offset_ms={str(k): int(v) for k, v in d.get("start_offset_ms", {}).items()},
            sources={str(k): bool(v) for k, v in d.get("sources", {}).items()},
            recovered=bool(d.get("recovered", False)),
        )
    except (KeyError, TypeError, ValueError, AttributeError) as e:
        raise ValueError(f"meta.json malformed: {e}") from e


def recovered_meta(
    started: datetime, durations: dict[str, float], offsets_ms: dict[str, int]
) -> Meta:
    """Meta for a session killed before it wrote one, from what is on disk."""
    longest = max(durations.values(), default=0.0)
    return Meta(
        started=started,
        ended=started + timedelta(seconds=longest),
        files={t: ALL_FILES[t] for t in durations},
        start_offset_ms={t: offsets_ms.get(t, 0) for t in durations},
        sources={"computer_audio": "system" in durations, "microphone": "mic" in durations,
                 "video": "video" in durations},
        recovered=True,
    )


_FIRST_FRAME = re.compile(r"^first_frame_wallclock: ([\d.]+)$", re.MULTILINE)


def first_frame_wallclock(video_log: str) -> float | None:
    """Wallclock of the first video frame, from video.log."""
    m = _FIRST_FRAME.search(video_log)
    return float(m.group(1)) if m else None


def audio_files(meta: Meta) -> dict[str, str]:
    """The audio tracks of a session (meta.files also lists the video)."""
    return {t: f for t, f in meta.files.items() if t in TRACK_FILES}


def recent_label(name: str, duration_s: int | None, done: bool) -> str:
    """Tray label: `2026.12.04-1014-2`, 2981 s -> `2026-12-04 10:14 (2) · 49:41`."""
    try:
        when = datetime.strptime(name[:15], NAME_FORMAT).strftime("%Y-%m-%d %H:%M")
    except ValueError:
        when = name
    nth = name[15:].lstrip("-")
    parts = [when + (f" ({nth})" if nth else "")]
    if duration_s is not None:
        parts.append(duration.clock(duration_s))
    if not done:
        parts.append("pending")
    return " · ".join(parts)


class State(Enum):
    EMPTY = "empty"  # no audio, no video
    NEEDS_RECOVERY = "needs_recovery"  # media on disk, no meta.json
    NEEDS_MIX = "needs_mix"
    NEEDS_REMUX = "needs_remux"  # video.mkv, no mixed.mp4
    NEEDS_TRANSCRIPT = "needs_transcript"
    DONE = "done"


def classify(names: set[str], transcription_enabled: bool) -> State:
    """State of a session folder from its file listing alone."""
    has_audio = bool(names & set(TRACK_FILES.values()))
    has_video = bool(names & {VIDEO, MIXED_VIDEO})  # video.mkv is removed once mixed.mp4 holds it
    if not (has_audio or has_video):
        return State.EMPTY
    if META not in names:
        return State.NEEDS_RECOVERY
    if has_audio and MIXED_AUDIO not in names:
        return State.NEEDS_MIX
    if VIDEO in names and MIXED_VIDEO not in names:
        return State.NEEDS_REMUX
    if has_audio and transcription_enabled and TRANSCRIPT not in names:
        return State.NEEDS_TRANSCRIPT
    return State.DONE


# --- I/O ---------------------------------------------------------------------


def read_meta(session_dir: Path) -> Meta:
    path = session_dir / META
    try:
        return meta_from_dict(json.loads(path.read_text()))
    except (OSError, json.JSONDecodeError, ValueError) as e:
        raise ValueError(f"{path}: {e}") from e


def write_json_atomic(path: Path, data: Any) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n")
    os.replace(tmp, path)


def write_text_atomic(path: Path, text: str) -> None:
    tmp = path.with_name(path.name + ".tmp")
    tmp.write_text(text)
    os.replace(tmp, path)


def list_sessions(root: Path) -> list[Path]:
    if not root.is_dir():
        return []
    return sorted(p for p in root.iterdir() if p.is_dir() and is_session_name(p.name))


def describe(session_dir: Path, transcription_enabled: bool) -> str:
    """recent_label for a session folder on disk."""
    try:
        seconds: int | None = read_meta(session_dir).duration_seconds
    except ValueError:  # no meta.json yet, or malformed
        seconds = None
    done = classify(set(os.listdir(session_dir)), transcription_enabled) is State.DONE
    return recent_label(session_dir.name, seconds, done)


def present_tracks(session_dir: Path, include_video: bool = False) -> dict[str, Path]:
    files = ALL_FILES if include_video else TRACK_FILES
    return {
        t: session_dir / f
        for t, f in files.items()
        if (session_dir / f).is_file() and (session_dir / f).stat().st_size > 0
    }

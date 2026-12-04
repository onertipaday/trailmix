"""Transcript data and rendering (pure). Same schema as upstream transcript.json."""

import re
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any

LABELS = {"mic": "Mic", "system": "System"}


@dataclass(frozen=True)
class Segment:
    speaker: str
    start_ms: int
    end_ms: int
    text: str


def from_track(
    speaker: str, raw: Iterable[tuple[float, float, str]], offset_ms: int
) -> list[Segment]:
    """(start_s, end_s, text) from the engine -> session-clock segments; drops empty text."""
    return [
        Segment(speaker, round(s * 1000) + offset_ms, round(e * 1000) + offset_ms, t.strip())
        for s, e, t in raw
        if t.strip()
    ]


# Parakeet detects the language per segment, so in a non-English call a short
# backchannel ("sì", "mh") often comes out as English: "Yeah", "See", "Mm-hmm".
# On a 50-minute Italian call ~200 of 547 segments were such fillers. Only
# content-free words: "yes", "no", "so" and "sure" can be answers and stay.
FILLERS = frozenset({
    "yeah", "yep", "okay", "ok", "alright", "right", "really", "see", "say",
    "oh", "ah", "eh", "uh", "um", "hm", "hmm", "mm", "mmm", "mm-hmm", "uh-huh", "huh",
})


def is_filler(text: str) -> bool:
    """True when every word of the segment is a filler."""
    words = re.findall(r"[\w'-]+", text.lower())
    return bool(words) and all(w in FILLERS for w in words)


def drop_fillers(segments: Iterable[Segment]) -> tuple[list[Segment], int]:
    """(segments without the filler-only ones, how many were dropped)."""
    segs = list(segments)
    kept = [s for s in segs if not is_filler(s.text)]
    return kept, len(segs) - len(kept)


def merge(per_track: Mapping[str, Iterable[Segment]]) -> list[Segment]:
    segs = [s for track in per_track.values() for s in track]
    return sorted(segs, key=lambda s: (s.start_ms, s.speaker))


def to_dict(segments: Iterable[Segment], engine: str, model: str, created_at: str) -> dict[str, Any]:
    return {
        "engine": engine,
        "model": model,
        "created_at": created_at,
        "segments": [
            {"speaker": s.speaker, "start_ms": s.start_ms, "end_ms": s.end_ms, "text": s.text}
            for s in segments
        ],
    }


def clock(ms: int) -> str:
    h, rem = divmod(ms // 1000, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}"


def render(segments: Iterable[Segment], title: str) -> str:
    lines = [f"# {title}", ""]
    for s in segments:
        lines += [f"**[{clock(s.start_ms)}] {LABELS.get(s.speaker, s.speaker)}:** {s.text}", ""]
    return "\n".join(lines)

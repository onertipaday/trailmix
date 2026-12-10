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


# Reading aid for transcript.md.txt only; transcript.json keeps every segment.
# On a 50-minute call 94% of the pauses between two segments of one speaker
# were under 3 s; the cap keeps a timestamp at least once a minute.
PARAGRAPH_GAP_MS = 3_000
PARAGRAPH_MAX_MS = 60_000


def paragraphs(segments: Iterable[Segment], max_gap_ms: int = PARAGRAPH_GAP_MS,
               max_len_ms: int = PARAGRAPH_MAX_MS) -> list[Segment]:
    """Join consecutive segments of one speaker into one, unless the pause
    between them is longer than max_gap_ms or the result would span more
    than max_len_ms."""
    out: list[Segment] = []
    for s in segments:
        last = out[-1] if out else None
        if (last is not None and last.speaker == s.speaker
                and s.start_ms - last.end_ms <= max_gap_ms and s.end_ms - last.start_ms <= max_len_ms):
            out[-1] = Segment(last.speaker, last.start_ms, max(last.end_ms, s.end_ms), f"{last.text} {s.text}")
        else:
            out.append(s)
    return out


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
    """Markdown transcript, one paragraph per speaker turn (see `paragraphs`)."""
    lines = [f"# {title}", ""]
    for s in paragraphs(segments):
        lines += [f"**[{clock(s.start_ms)}] {LABELS.get(s.speaker, s.speaker)}:** {s.text}", ""]
    return "\n".join(lines)

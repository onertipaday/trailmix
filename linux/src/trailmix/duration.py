"""Parse and describe recording durations ("Stop after", `trailmix timer`).

Accepted: a bare number (minutes), `70m`, `90s`, `1h`, `1h10m`, `1h10m30s`,
`1:10` (h:mm) and `1:10:30` (h:mm:ss).
"""

import re

MAX_TIMER_SECONDS = 8 * 3600

_UNITS = re.compile(r"^(?:(\d+)h)?(?:(\d+)m)?(?:(\d+)s)?$")
_CLOCK = re.compile(r"^(\d+):([0-5]\d)(?::([0-5]\d))?$")


def parse_duration(text: str, max_seconds: float = MAX_TIMER_SECONDS) -> float:
    """Return seconds; raise ValueError with a readable reason."""
    s = text.strip().lower().replace(" ", "")
    seconds = _parse(s)
    if seconds is None:
        raise ValueError(f"can't read {text!r}: try 70, 70m, 1:10 or 1h10m")
    if seconds <= 0:
        raise ValueError("a recording has to run for longer than zero seconds")
    if seconds > max_seconds:
        raise ValueError(f"{describe(max_seconds)} is the longest a recording can be set to run")
    return float(seconds)


def _parse(s: str) -> int | None:
    if s.isdigit():
        return int(s) * 60
    if m := _CLOCK.match(s):
        h, mm, ss = m.groups()
        return int(h) * 3600 + int(mm) * 60 + int(ss or 0)
    if s and (m := _UNITS.match(s)) and any(m.groups()):
        h, mm, ss = (int(g or 0) for g in m.groups())
        return h * 3600 + mm * 60 + ss
    return None


def describe(seconds: float) -> str:
    """`4200` -> `1 hour 10 minutes`."""
    total = int(round(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    parts = [
        f"{n} {unit}{'' if n == 1 else 's'}"
        for n, unit in ((h, "hour"), (m, "minute"), (s, "second"))
        if n
    ]
    return " ".join(parts) or "0 seconds"


def clock(seconds: float) -> str:
    """`4200` -> `1:10:00`, `75` -> `1:15`."""
    total = max(0, int(seconds))
    h, rem = divmod(total, 3600)
    m, s = divmod(rem, 60)
    return f"{h}:{m:02d}:{s:02d}" if h else f"{m}:{s:02d}"

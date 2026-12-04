"""Audio capture through PipeWire's PulseAudio interface and one ffmpeg process.

One ffmpeg with one input per source and one output per track: the
microphone source and the monitor of the output sink ("computer audio"),
each written to its own Ogg/Opus file. Ogg is written page by page with no
index to finalize, so everything already on disk survives a kill -9 (the
role CAF plays upstream).

ffmpeg stamps each PulseAudio input with the wallclock time it opened; the
difference between those is each track's start offset.
"""

import re
import signal
import subprocess
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path

from trailmix import session

MIC_BITRATE = "64k"
SYSTEM_BITRATE = "96k"


@dataclass(frozen=True)
class Source:
    track: str  # "mic" | "system"
    device: str  # PulseAudio source name (a sink monitor for "system")
    channels: int
    bitrate: str


def plan_sources(
    microphone: bool, computer_audio: bool, mic_source: str, system_sink: str
) -> tuple[Source, ...]:
    out = []
    if microphone:
        out.append(Source("mic", mic_source, 1, MIC_BITRATE))
    if computer_audio:
        out.append(Source("system", f"{system_sink}.monitor", 2, SYSTEM_BITRATE))
    return tuple(out)


def record_command(sources: Sequence[Source], session_dir: Path) -> list[str]:
    if not sources:
        raise ValueError("nothing to record: both sources are off")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "info", "-y"]
    for s in sources:
        cmd += ["-f", "pulse", "-name", "trailmix", "-stream_name", s.track, "-i", s.device]
    for i, s in enumerate(sources):
        cmd += [
            "-map", f"{i}:a", "-ac", str(s.channels),
            "-c:a", "libopus", "-b:a", s.bitrate,
            "-page_duration", "1000000",  # flush an Ogg page at least every second
            str(session_dir / session.TRACK_FILES[s.track]),
        ]
    return cmd


_INPUT_START = re.compile(
    r"^Input #(\d+), pulse, from .*?\n\s+Duration: N/A, start: ([\d.]+)", re.MULTILINE
)


def input_starts(ffmpeg_log: str) -> dict[int, float]:
    """Input index -> wallclock start, from ffmpeg's stream banner."""
    return {int(i): float(t) for i, t in _INPUT_START.findall(ffmpeg_log)}


def track_starts(tracks: Sequence[str], starts_by_input: dict[int, float]) -> dict[str, float]:
    """Input index -> track name, for inputs ffmpeg reported a start for."""
    return {t: starts_by_input[i] for i, t in enumerate(tracks) if i in starts_by_input}


def start_offsets_ms(tracks: Sequence[str], starts: dict[str, float]) -> dict[str, int]:
    """Offset of each track from the earliest start (audio and video share one
    wallclock). Tracks with no known start default to 0."""
    if not starts:
        return {t: 0 for t in tracks}
    first = min(starts.values())
    return {t: round((starts[t] - first) * 1000) if t in starts else 0 for t in tracks}


# --- I/O ---------------------------------------------------------------------


def pactl(*args: str) -> str:
    return subprocess.run(
        ["pactl", *args], check=True, capture_output=True, text=True, timeout=10
    ).stdout.strip()


def default_source() -> str:
    return pactl("get-default-source")


def default_sink() -> str:
    return pactl("get-default-sink")


def list_names(kind: str) -> list[str]:
    """`pactl list short sources|sinks` -> names."""
    return [line.split("\t")[1] for line in pactl("list", "short", kind).splitlines() if "\t" in line]


_PR_SET_PDEATHSIG = 1


def _libc_prctl() -> Callable[..., int]:
    import ctypes

    return ctypes.CDLL("libc.so.6", use_errno=True).prctl


def _die_with_parent(prctl: Callable[..., int]) -> Callable[[], None]:
    """preexec_fn for the ffmpeg child: get SIGINT (a clean, finalizing stop) if trailmix dies.

    Without this a kill -9 of trailmix leaves ffmpeg recording forever.
    prctl is resolved in the parent: loading a library between fork and exec
    can deadlock when another thread (the tray's worker) held the loader lock.
    """
    def preexec() -> None:
        prctl(_PR_SET_PDEATHSIG, signal.SIGINT)

    return preexec


class Recorder:
    """A running ffmpeg capture.

    Stateful on purpose: it owns a child process whose lifetime spans many
    GUI events. Everything it decides is computed by the pure functions above.
    """

    def __init__(self, sources: Sequence[Source], session_dir: Path):
        self.sources = tuple(sources)
        self.session_dir = session_dir
        self.log_path = session_dir / session.CAPTURE_LOG
        self._log = self.log_path.open("w")
        self.proc = subprocess.Popen(
            record_command(self.sources, session_dir),
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=self._log,
            preexec_fn=_die_with_parent(_libc_prctl()),  # noqa: PLW1509 - only a prctl call, see _die_with_parent
            start_new_session=True,  # terminal Ctrl-C reaches trailmix only; it stops ffmpeg itself
        )

    def running(self) -> bool:
        return self.proc.poll() is None

    def starts(self) -> dict[str, float]:
        """Track -> wallclock time its input opened."""
        return track_starts([s.track for s in self.sources], input_starts(self.log_path.read_text()))

    def stop(self, timeout: float = 15.0) -> int:
        """SIGINT lets ffmpeg flush and close the files; kill only if it hangs."""
        if self.running():
            self.proc.send_signal(signal.SIGINT)
            try:
                self.proc.wait(timeout)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self._log.close()
        return self.proc.returncode

    def tail(self, lines: int = 5) -> str:
        return "\n".join(self.log_path.read_text().splitlines()[-lines:])

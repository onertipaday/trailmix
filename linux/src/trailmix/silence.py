"""Stop a recording that has gone quiet (the call ended, the recording didn't).

"Quiet" counts sound, not silence: a room is never silent (typing, a door, a
notification chime), so waiting for N minutes of unbroken silence never ends.
Instead: fewer than MIN_SOUND_S seconds of sound in the last window, on all
recorded tracks together. A 100 ms frame is "sound" when its RMS is above
SOUND_DBFS.

Measured on a 50-minute call (H340 headset, call ended at 21 min, recording
left running): every 10-minute window during the call held >= 451 s of
sound; windows after it held a median of 0.6 s, at most 22 s.

The rule is armed only after ARM_AFTER_SOUND_S of sound, so a recording
started early, in a call's lobby, is not stopped before the meeting begins.
"""

import collections
import subprocess
import threading
import time
from collections.abc import Sequence
from dataclasses import dataclass, replace
from enum import Enum

import numpy as np

from trailmix import capture, duration
from trailmix.log import log

SAMPLE_RATE = 8000
FRAME_S = 0.1
FRAME_BYTES = int(SAMPLE_RATE * FRAME_S) * 2  # s16le mono
SOUND_DBFS = -45.0
MIN_SOUND_S = 10.0
ARM_AFTER_SOUND_S = 60.0
GRACE_S = 120.0


def frame_has_sound(frame: bytes) -> bool:
    """One s16le mono frame: RMS above SOUND_DBFS?"""
    x = np.frombuffer(frame, dtype=np.int16).astype(np.float64) / 32768
    if x.size == 0:
        return False
    return 10 * np.log10(np.mean(x**2) + 1e-12) > SOUND_DBFS


class SilenceAction(Enum):
    NONE = "none"
    WARN = "warn"  # quiet: stop in GRACE_S unless sound comes back
    RESUMED = "resumed"  # sound came back after a warning
    STOP = "stop"


@dataclass(frozen=True)
class SilenceState:
    warned_at: float | None = None  # monotonic time of the pending warning


@dataclass(frozen=True)
class SilenceCheck:
    state: SilenceState
    action: SilenceAction


def check(state: SilenceState, now: float, sound_in_window_s: float, total_sound_s: float,
          window_s: float) -> SilenceCheck:
    """What the silence rule says now (checked about once a second). window_s 0 = off."""
    if window_s <= 0 or total_sound_s < ARM_AFTER_SOUND_S:
        return SilenceCheck(SilenceState(), SilenceAction.NONE)
    if sound_in_window_s >= MIN_SOUND_S:
        action = SilenceAction.RESUMED if state.warned_at is not None else SilenceAction.NONE
        return SilenceCheck(SilenceState(), action)
    if state.warned_at is None:
        return SilenceCheck(replace(state, warned_at=now), SilenceAction.WARN)
    if now - state.warned_at >= GRACE_S:
        return SilenceCheck(state, SilenceAction.STOP)
    return SilenceCheck(state, SilenceAction.NONE)


def message(action: SilenceAction, window_s: float) -> str:
    """Notification text for an action ("" for NONE)."""
    return {
        SilenceAction.WARN: f"almost no sound for {duration.describe(window_s)}: recording stops in "
                            f"{duration.describe(GRACE_S)} unless sound comes back",
        SilenceAction.RESUMED: "sound again: recording continues",
        SilenceAction.STOP: f"almost no sound for {duration.describe(window_s + GRACE_S)}, recording stopped",
    }.get(action, "")


def monitor_command(devices: Sequence[str]) -> list[str]:
    """ffmpeg reading the recorded sources again, summed to 8 kHz mono s16le on stdout."""
    if not devices:
        raise ValueError("no audio sources to monitor")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error"]
    for d in devices:
        cmd += ["-f", "pulse", "-name", "trailmix", "-stream_name", "level", "-i", d]
    if len(devices) > 1:
        ins = "".join(f"[{i}:a]" for i in range(len(devices)))
        cmd += ["-filter_complex", f"{ins}amix=inputs={len(devices)}:normalize=0[a]", "-map", "[a]"]
    return [*cmd, "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "s16le", "pipe:1"]


# --- I/O ---------------------------------------------------------------------


class SoundMonitor:
    """Counts frames with sound from a separate ffmpeg, so the recording itself
    is untouched; if this one fails, only the silence stop is lost.

    Stateful on purpose: a reader thread fills a time-stamped record that the
    tray's once-a-second check reads; a lock guards it.
    """

    def __init__(self, cmd: list[str]):
        self._lock = threading.Lock()
        self._sound_times: collections.deque[float] = collections.deque()
        self._total_frames = 0
        self._stopping = False
        self.proc = subprocess.Popen(
            cmd, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,  # an unread pipe could fill
            preexec_fn=capture._die_with_parent(capture._libc_prctl()),  # noqa: PLW1509 - only a prctl call
        )
        self._thread = threading.Thread(target=self._read, name="sound-monitor", daemon=True)
        self._thread.start()

    def _read(self) -> None:
        assert self.proc.stdout is not None
        while len(frame := self.proc.stdout.read(FRAME_BYTES)) == FRAME_BYTES:
            if frame_has_sound(frame):
                with self._lock:
                    self._sound_times.append(time.monotonic())
                    self._total_frames += 1
        if not self._stopping:
            code = self.proc.wait()
            log.warning("sound monitor ended (ffmpeg exit %s); no stop on silence for this recording", code)

    def alive(self) -> bool:
        return self._thread.is_alive()

    def sound_seconds(self, window_s: float, now: float) -> tuple[float, float]:
        """(seconds of sound in the last window_s, seconds of sound since start)."""
        with self._lock:
            while self._sound_times and self._sound_times[0] < now - window_s:
                self._sound_times.popleft()
            return len(self._sound_times) * FRAME_S, self._total_frames * FRAME_S

    def stop(self) -> None:
        self._stopping = True
        if self.proc.poll() is None:
            self.proc.terminate()
            try:
                self.proc.wait(5)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait()
        self._thread.join(5)

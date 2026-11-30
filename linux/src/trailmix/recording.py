"""Start/stop one recording and enforce its time limit. Shared by tray and CLI."""

import fcntl
import os
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import IO

from trailmix import capture, echo, paths, session
from trailmix.config import Config
from trailmix.log import log

WARN_BEFORE_END_S = 5 * 60


@dataclass(frozen=True)
class Limit:
    """`user_s`: the "Stop after" total length (None = off). `cap_s`: max_recording_hours."""

    user_s: float | None
    cap_s: float | None
    warned: bool = False

    def end_s(self) -> float | None:
        ends = [x for x in (self.user_s, self.cap_s) if x]
        return min(ends) if ends else None

    def remaining(self, elapsed: float) -> float | None:
        end = self.end_s()
        return None if end is None else end - elapsed

    def extended(self, seconds: float, elapsed: float) -> "Limit":
        """Push the end back. With no user limit set, extend from now."""
        base = self.user_s if self.user_s is not None else elapsed
        new = base + seconds
        cap = self.cap_s
        if cap and new > cap:  # an explicit extension also lifts the backstop
            cap = new
        return replace(self, user_s=new, cap_s=cap, warned=False)


def limit_for(cfg: Config, user_s: float | None) -> Limit:
    cap = cfg.max_recording_hours * 3600 if cfg.max_recording_hours > 0 else None
    return Limit(user_s, cap)


def acquire_lock() -> IO[str]:
    """One recorder per user. Held (by keeping the file open) for the process lifetime."""
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    f = paths.lock_file().open("w")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit("another trailmix is already running (tray or `trailmix record`)") from None
    f.write(str(os.getpid()))
    f.flush()
    return f


class Recording:
    """A live recording. Owns ffmpeg (and the echo canceller, if on)."""

    def __init__(self, cfg: Config, limit: Limit):
        root = cfg.recordings_dir
        root.mkdir(parents=True, exist_ok=True)
        self.started = datetime.now().astimezone()
        self.t0 = time.monotonic()
        taken = {p.name for p in root.iterdir()}
        self.dir: Path = root / session.session_name(self.started, taken)
        self.dir.mkdir()
        self.limit = limit
        self.cfg = cfg
        self.echo: echo.EchoSetup | None = None

        sink = cfg.system_sink or capture.default_sink()
        mic = cfg.mic_source or capture.default_source()
        if cfg.echo_cancellation and cfg.microphone:
            self.echo = echo.enable(mic, sink)
            mic = self.echo.mic_source
        sources = capture.plan_sources(cfg.microphone, cfg.computer_audio, mic, sink)
        log.info("recording %s: %s", self.dir, ", ".join(f"{s.track}={s.device}" for s in sources))
        try:
            self.recorder = capture.Recorder(sources, self.dir)
        except Exception:
            self._release_echo()
            raise

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    def alive(self) -> bool:
        return self.recorder.running()

    def stop(self) -> session.Meta:
        code = self.recorder.stop()
        ended = datetime.now().astimezone()
        self._release_echo()
        if code not in (0, 255):  # 255: ffmpeg's exit code after SIGINT
            log.warning("ffmpeg exited with %s:\n%s", code, self.recorder.tail())
        present = session.present_tracks(self.dir)
        meta = session.Meta(
            started=self.started,
            ended=ended,
            files={t: p.name for t, p in present.items()},
            start_offset_ms={t: v for t, v in self.recorder.offsets_ms().items() if t in present},
            sources={"computer_audio": self.cfg.computer_audio, "microphone": self.cfg.microphone},
        )
        if present:
            session.write_json_atomic(self.dir / session.META, meta.to_dict())
        log.info("stopped %s after %ss", self.dir.name, meta.duration_seconds)
        return meta

    def _release_echo(self) -> None:
        if self.echo:
            try:
                echo.disable(self.echo)
            except Exception as e:
                log.warning("could not undo echo cancellation routing: %s", e)
            self.echo = None

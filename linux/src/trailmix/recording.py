"""Start/stop one recording and enforce its time limit. Shared by tray and CLI.

Decisions (which devices, whether to cancel echo, what the time limit says,
what goes in meta.json) are pure functions at the top; `start` and
`Recording` below only carry them out.
"""

import fcntl
import os
import subprocess
import time
from collections.abc import Sequence
from contextlib import ExitStack
from dataclasses import dataclass, replace
from datetime import datetime
from enum import Enum
from pathlib import Path
from typing import IO, TYPE_CHECKING

from trailmix import capture, duration, echo, paths, portal, session, silence
from trailmix.config import Config
from trailmix.log import log, session_log

if TYPE_CHECKING:
    from trailmix.video import VideoRecorder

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


class LimitAction(Enum):
    NONE = "none"
    WARN = "warn"  # notify once, 5 minutes before the end
    STOP = "stop"


@dataclass(frozen=True)
class LimitCheck:
    limit: Limit  # the limit to keep (with `warned` set once the warning is due)
    action: LimitAction
    label: str  # remaining time for the tray, only when the user set a limit


def check_limit(limit: Limit, elapsed: float) -> LimitCheck:
    """What the time limit says at `elapsed` seconds (checked once a second)."""
    remaining = limit.remaining(elapsed)
    if remaining is None:
        return LimitCheck(limit, LimitAction.NONE, "")
    if remaining <= 0:
        return LimitCheck(limit, LimitAction.STOP, "")
    label = duration.clock(remaining) if limit.user_s else ""
    if remaining <= WARN_BEFORE_END_S and not limit.warned:
        return LimitCheck(replace(limit, warned=True), LimitAction.WARN, label)
    return LimitCheck(limit, LimitAction.NONE, label)


@dataclass(frozen=True)
class AudioPlan:
    sources: tuple[capture.Source, ...]
    echo_masters: tuple[str, str] | None  # (mic, sink) for module-echo-cancel, if it runs


def needs_default_sink(cfg: Config) -> bool:
    """The output sink is needed for computer audio, as the echo reference,
    and in auto mode to decide whether there is echo at all."""
    return cfg.computer_audio or (cfg.microphone and cfg.echo_cancellation != "off")


def check_mic(mic: str, sources: Sequence[str]) -> None:
    """A misspelled mic would record silence through the echo canceller
    (which accepts any name), so it is refused up front."""
    if mic not in sources:
        raise ValueError(f"microphone {mic!r} not found (see `pactl list short sources`)")


def plan_audio(cfg: Config, mic: str, sink: str, cancel_echo: bool) -> AudioPlan:
    """What ffmpeg records, given the resolved mic source and output sink.
    With echo cancellation the mic is recorded from the canceller's source."""
    cancel = cancel_echo and cfg.microphone
    sources = capture.plan_sources(cfg.microphone, cfg.computer_audio,
                                   echo.EC_SOURCE if cancel else mic, sink)
    return AudioPlan(sources, (mic, sink) if cancel else None)


def stopped_meta(started: datetime, ended: datetime, present: Sequence[str],
                 starts: dict[str, float], sources: dict[str, bool]) -> session.Meta:
    """meta.json for a recording that stopped normally. `present`: tracks with
    data on disk; `starts`: wallclock start of each track that reported one."""
    return session.Meta(
        started=started,
        ended=ended,
        files={t: session.ALL_FILES[t] for t in present},
        start_offset_ms=capture.start_offsets_ms(list(present), {t: v for t, v in starts.items() if t in present}),
        sources=dict(sources),
    )


# --- I/O ---------------------------------------------------------------------


def acquire_lock() -> IO[str]:
    """One recorder per user. Held (by keeping the file open) for the process
    lifetime; the file holds its PID, for `trailmix toggle`. Opened without
    truncating: a refused second trailmix must not erase the holder's PID."""
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    f = paths.lock_file().open("a+")
    try:
        fcntl.flock(f, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        f.close()
        raise SystemExit("another trailmix is already running (tray or `trailmix record`)") from None
    f.truncate(0)
    f.write(str(os.getpid()))
    f.flush()
    return f


def lock_holder() -> int | None:
    """PID of the running trailmix (tray or `trailmix record`); None if none runs.
    Raises ValueError if one runs but its PID is unreadable (a version that
    erased it, see acquire_lock)."""
    try:
        f = paths.lock_file().open("r")
    except FileNotFoundError:
        return None
    with f:
        try:
            fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError:  # held: someone is running
            text = f.read().strip()
            if not text.isdigit():
                raise ValueError("trailmix is running but its PID is unknown: quit and restart it") from None
            return int(text)
        return None


@dataclass(frozen=True)
class Recording:
    """A running recording.

    Stateful by necessity: it holds OS resources from `start` to `stop` (the
    ffmpeg process, the video pipeline, the portal session, the echo
    canceller). `resources` undoes them in reverse order of acquisition.
    """

    dir: Path
    started: datetime
    t0: float  # monotonic clock at start
    sources: dict[str, bool]
    echo_decision: echo.Decision | None  # None: no microphone
    recorder: capture.Recorder | None
    video: "VideoRecorder | None"
    sound: silence.SoundMonitor | None  # for the stop on silence; None: no audio
    resources: ExitStack

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

    def sound_seconds(self, window_s: float) -> tuple[float, float] | None:
        """(sound in the last window_s, sound since start), or None when not measured."""
        if self.sound is None or not self.sound.alive():
            return None
        return self.sound.sound_seconds(window_s, time.monotonic())

    def problem(self) -> str | None:
        """Why the recording can't go on, if it can't (checked once a second)."""
        if self.recorder and not self.recorder.running():
            return "ffmpeg stopped on its own:\n" + self.recorder.tail()
        if self.video and (err := self.video.error()):
            return f"video stopped: {err}"
        return None

    def stop(self) -> session.Meta:
        code = self.recorder.stop() if self.recorder else 0
        if self.video and not self.video.stop():
            log.warning("video did not stop cleanly; see %s", session.VIDEO_LOG)
        ended = datetime.now().astimezone()
        starts = self.recorder.starts() if self.recorder else {}
        if self.video and self.video.first_frame is not None:
            starts["video"] = self.video.first_frame
        self.resources.close()
        if code not in (0, 255):  # 255: ffmpeg's exit code after SIGINT
            log.warning("ffmpeg exited with %s:\n%s", code, self.recorder.tail() if self.recorder else "")
        present = session.present_tracks(self.dir, include_video=True)
        meta = stopped_meta(self.started, ended, list(present), starts, self.sources)
        if present:
            session.write_json_atomic(self.dir / session.META, meta.to_dict())
        log.info("stopped %s after %ss", self.dir.name, meta.duration_seconds)
        return meta


def start(cfg: Config) -> Recording:
    """Start recording. Order: devices and the echo decision (cheap checks
    first), portal (the picker may wait on the user, so it comes before the
    folder exists), video, echo canceller, audio. If any step fails, what was
    started is undone and a media-free folder removed."""
    if not (cfg.microphone or cfg.computer_audio or cfg.video):
        raise ValueError("nothing to record: microphone, computer audio and video are all off")
    mic = (cfg.mic_source or capture.default_source()) if cfg.microphone else ""
    if cfg.microphone:
        check_mic(mic, capture.list_names("sources"))
    sink = (cfg.system_sink or capture.default_sink()) if needs_default_sink(cfg) else ""
    decision = _echo_decision(cfg, sink, mic) if cfg.microphone else None
    plan = plan_audio(cfg, mic, sink, decision is not None and decision.on)
    root = cfg.recordings_dir
    root.mkdir(parents=True, exist_ok=True)
    with ExitStack() as stack:
        remembered = portal.load_remembered() if cfg.video else None
        stream = _open_stream(stack, remembered) if cfg.video else None
        started = datetime.now().astimezone()
        t0 = time.monotonic()
        session_dir = root / session.session_name(started, {p.name for p in root.iterdir()})
        session_dir.mkdir()
        try:
            if decision:
                session_log(session_dir, f"echo cancellation {'on' if decision.on else 'off'} ({decision.reason})")
            video = _start_video(stack, stream, remembered is not None, cfg, session_dir) if stream else None
            if plan.echo_masters:
                stack.callback(_undo_echo, echo.enable(*plan.echo_masters))
            log.info("recording %s: %s", session_dir,
                     ", ".join(f"{s.track}={s.device}" for s in plan.sources) or "video only")
            recorder = capture.Recorder(plan.sources, session_dir) if plan.sources else None
            sound = _start_sound_monitor(stack, plan.sources) if plan.sources and cfg.stop_after_silence_minutes > 0 \
                else None
        except BaseException:
            stack.close()
            _remove_if_no_media(session_dir)
            raise
        sources = {"computer_audio": cfg.computer_audio, "microphone": cfg.microphone, "video": cfg.video}
        return Recording(session_dir, started, t0, sources, decision, recorder, video, sound, stack.pop_all())


def _start_sound_monitor(stack: ExitStack, sources: Sequence[capture.Source]) -> silence.SoundMonitor | None:
    """Optional: if it can't start, the recording goes on without the stop on silence."""
    try:
        monitor = silence.SoundMonitor(silence.monitor_command([s.device for s in sources]))
    except OSError as e:
        log.warning("no stop on silence for this recording: %s", e)
        return None
    stack.callback(monitor.stop)
    return monitor


def _echo_decision(cfg: Config, sink: str, mic: str) -> echo.Decision:
    if cfg.echo_cancellation != "auto":
        return echo.decide(cfg.echo_cancellation, None, None)
    try:
        output, mic_info = echo.output_info(sink), echo.mic_info(mic)
    except (subprocess.SubprocessError, ValueError, OSError) as e:  # e.g. a pactl without -f json
        return echo.Decision(False, f"auto: couldn't read what {sink} and {mic} are ({e})")
    return echo.decide("auto", output, mic_info)


Opened = tuple[portal.Stream, ExitStack]


def _open_stream(stack: ExitStack, remembered: portal.Remembered | None) -> Opened:
    """Open a portal stream (may raise PortalCancelled). Its cleanup gets its
    own stack, nested in `stack`, so a failed stream can be closed alone."""
    stream = portal.start(remembered)
    own = stack.enter_context(ExitStack())
    own.callback(_close_stream, stream)
    if stream.restore_token:
        portal.save_remembered(portal.Remembered(stream.restore_token, stream.source_type))
    return stream, own


def _start_video(stack: ExitStack, opened: Opened, restored: bool, cfg: Config,
                 session_dir: Path) -> "VideoRecorder":
    """Start the pipeline on the portal stream. A remembered source that no
    longer exists (its window was closed: the portal still hands out a node
    id, but no stream behind it) is forgotten and the picker shown instead."""
    from trailmix import video  # imports GStreamer: only when video is on

    stream, own = opened
    try:
        rec = video.VideoRecorder(video.portal_source(stream.fd, stream.node_id), cfg.codec, cfg.fps, session_dir)
        own.callback(rec.release)
        err = rec.wait_started()
    except RuntimeError as e:  # the pipeline can refuse to start outright
        err = str(e)
    if err is None:
        log.info("video: %s via %s", portal.SOURCE_NAMES.get(stream.source_type, "?"), rec.encoder.element)
        return rec
    own.close()  # this pipeline, then this portal session
    if restored and "target not found" in err:
        log.info("the remembered screen/window is gone; asking again")
        portal.save_remembered(None)
        return _start_video(stack, _open_stream(stack, None), False, cfg, session_dir)
    raise RuntimeError(f"video capture failed: {err}")


def _close_stream(stream: portal.Stream) -> None:
    portal.close(stream.session_handle)
    try:
        os.close(stream.fd)
    except OSError:
        pass


def _undo_echo(setup: echo.EchoSetup) -> None:
    try:
        echo.disable(setup)
    except Exception as e:  # noqa: BLE001 - cleanup path: warn, and remove_stale() retries next start
        log.warning("could not undo echo cancellation routing: %s", e)


def _remove_if_no_media(session_dir: Path) -> None:
    """After a failed start, drop the folder this run just created if it holds
    no recorded media, so recovery doesn't trip over an empty video.mkv."""
    media = [session_dir / f for f in session.ALL_FILES.values()]
    if any(m.is_file() and m.stat().st_size > 0 for m in media):
        return
    for f in session_dir.iterdir():
        f.unlink()
    session_dir.rmdir()
    log.info("removed %s: recording failed to start", session_dir.name)

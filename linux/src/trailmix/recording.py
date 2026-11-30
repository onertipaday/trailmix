"""Start/stop one recording and enforce its time limit. Shared by tray and CLI."""

import fcntl
import os
import time
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import IO, TYPE_CHECKING

from trailmix import capture, echo, paths, portal, session
from trailmix.config import Config
from trailmix.log import log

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
    """A live recording. Owns ffmpeg, the video pipeline and portal session, and
    the echo canceller, whichever are on. Start order: portal (the picker may
    wait on the user), video, then audio; stop runs in reverse."""

    def __init__(self, cfg: Config, limit: Limit):
        if not (cfg.microphone or cfg.computer_audio or cfg.video):
            raise ValueError("nothing to record: microphone, computer audio and video are all off")
        root = cfg.recordings_dir
        root.mkdir(parents=True, exist_ok=True)
        self.cfg = cfg
        self.limit = limit
        self.echo: echo.EchoSetup | None = None
        self.stream: portal.Stream | None = None
        self.video: "VideoRecorder | None" = None
        self.recorder: capture.Recorder | None = None
        self._restored = False

        if cfg.video:  # before the folder exists: the picker may be cancelled
            self._open_portal(portal.load_remembered())

        self.started = datetime.now().astimezone()
        self.t0 = time.monotonic()
        taken = {p.name for p in root.iterdir()}
        self.dir: Path = root / session.session_name(self.started, taken)
        self.dir.mkdir()
        try:
            if self.stream:
                self._start_video(restored=self._restored)
                log.info("video: %s via %s", portal.SOURCE_NAMES.get(self.stream.source_type, "?"),
                         self.video.encoder.element)
            needs_sink = cfg.computer_audio or (cfg.echo_cancellation and cfg.microphone)
            sink = (cfg.system_sink or capture.default_sink()) if needs_sink else ""
            mic = (cfg.mic_source or capture.default_source()) if cfg.microphone else ""
            if cfg.echo_cancellation and cfg.microphone:
                self.echo = echo.enable(mic, sink)
                mic = self.echo.mic_source
            sources = capture.plan_sources(cfg.microphone, cfg.computer_audio, mic, sink)
            log.info("recording %s: %s", self.dir, ", ".join(f"{s.track}={s.device}" for s in sources) or "video only")
            if sources:
                self.recorder = capture.Recorder(sources, self.dir)
        except Exception:
            self._release()
            _remove_if_no_media(self.dir)
            raise

    def _open_portal(self, remembered: portal.Remembered | None) -> None:
        self.stream = portal.start(remembered)  # may raise PortalCancelled
        self._restored = remembered is not None
        if self.stream.restore_token:
            portal.save_remembered(portal.Remembered(self.stream.restore_token, self.stream.source_type))

    def _start_video(self, restored: bool) -> None:
        """Start the pipeline on the portal stream. A remembered source that no
        longer exists (its window was closed: the portal still hands out a node
        id, but no stream behind it) is forgotten and the picker shown instead."""
        from trailmix import video  # imports GStreamer: only when video is on

        assert self.stream is not None
        try:
            self.video = video.VideoRecorder(video.portal_source(self.stream.fd, self.stream.node_id),
                                             self.cfg.codec, self.cfg.fps, self.dir)
            err = self.video.wait_started()
        except RuntimeError as e:  # the pipeline can refuse to start outright
            err = str(e)
        if err is None:
            return
        self._close_video()
        if restored and "target not found" in err:
            log.info("the remembered screen/window is gone; asking again")
            portal.save_remembered(None)
            self._open_portal(None)
            self._start_video(restored=False)
            return
        raise RuntimeError(f"video capture failed: {err}")

    def _close_video(self) -> None:
        if self.video:
            self.video.release()
            self.video = None
        if self.stream:
            portal.close(self.stream.session_handle)
            try:
                os.close(self.stream.fd)
            except OSError:
                pass
            self.stream = None

    def elapsed(self) -> float:
        return time.monotonic() - self.t0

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
        self._release()  # drops self.video: read its first frame above
        if code not in (0, 255):  # 255: ffmpeg's exit code after SIGINT
            log.warning("ffmpeg exited with %s:\n%s", code, self.recorder.tail() if self.recorder else "")
        present = session.present_tracks(self.dir, include_video=True)
        meta = session.Meta(
            started=self.started,
            ended=ended,
            files={t: p.name for t, p in present.items()},
            start_offset_ms=capture.start_offsets_ms(list(present), {t: v for t, v in starts.items() if t in present}),
            sources={"computer_audio": self.cfg.computer_audio, "microphone": self.cfg.microphone,
                     "video": self.cfg.video},
        )
        if present:
            session.write_json_atomic(self.dir / session.META, meta.to_dict())
        log.info("stopped %s after %ss", self.dir.name, meta.duration_seconds)
        return meta

    def _release(self) -> None:
        """Undo routing and close the portal session. Safe to call more than once."""
        self._close_video()
        if self.echo:
            try:
                echo.disable(self.echo)
            except Exception as e:
                log.warning("could not undo echo cancellation routing: %s", e)
            self.echo = None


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

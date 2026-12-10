"""What happens after a recording stops: recover -> mix -> transcribe -> on_stop.

Each step checks the folder first, so the same pipeline finishes a fresh
session, resumes one interrupted at any step, and is a no-op on a done one.
"""

import ctypes
import gc
import os
import queue
import shlex
import subprocess
import threading
from collections.abc import Callable
from datetime import datetime
from pathlib import Path

from trailmix import capture, engine, mixdown, session, transcript
from trailmix.config import Config
from trailmix.log import log, session_log
from trailmix.notify import notify

StatusFn = Callable[[str], None]


def recover_meta(session_dir: Path) -> session.Meta:
    tracks = session.present_tracks(session_dir, include_video=True)
    durations = {t: mixdown.probe_duration(p) for t, p in tracks.items()}
    starts: dict[str, float] = {}
    log_path = session_dir / session.CAPTURE_LOG
    if log_path.is_file():
        order = [t for t in ("mic", "system") if t in tracks]  # same order record_command uses
        starts = capture.track_starts(order, capture.input_starts(log_path.read_text()))
    video_log = session_dir / session.VIDEO_LOG
    if (
        "video" in tracks
        and video_log.is_file()
        and (first := session.first_frame_wallclock(video_log.read_text())) is not None
    ):
        starts["video"] = first
    offsets = capture.start_offsets_ms(list(tracks), starts)
    try:
        started = datetime.strptime(session_dir.name[:15], session.NAME_FORMAT).astimezone()
    except ValueError:
        started = datetime.fromtimestamp(session_dir.stat().st_mtime).astimezone()
    meta = session.recovered_meta(started, durations, offsets)
    session.write_json_atomic(session_dir / session.META, meta.to_dict())
    session_log(session_dir, "recovered meta.json: session never stopped cleanly")
    return meta


def transcribe(session_dir: Path, meta: session.Meta, recognize: engine.Recognizer, model: str,
               drop_fillers: bool) -> int:
    per_track: dict[str, list[transcript.Segment]] = {}
    for track, fname in session.audio_files(meta).items():
        path = session_dir / fname
        if not path.is_file():
            session_log(session_dir, f"skipping missing track {fname}")
            continue
        session_log(session_dir, f"transcribing {fname}")
        try:
            raw = recognize(engine.decode(path))
        except Exception as e:  # noqa: BLE001 - one bad track must not lose the other
            session_log(session_dir, f"skipping {fname}: {e}")
            continue
        per_track[track] = transcript.from_track(track, raw, meta.start_offset_ms.get(track, 0))
    if not per_track:
        raise RuntimeError("every track failed to transcribe")
    segments = transcript.merge(per_track)
    if drop_fillers:
        segments, dropped = transcript.drop_fillers(segments)
        session_log(session_dir, f"dropped {dropped} filler-only segments (transcription.drop_fillers)")
    created = datetime.now().astimezone().isoformat(timespec="seconds")
    # Readable file first, JSON last: transcript.json is the "done" marker.
    readable = transcript.render(segments, session_dir.name)
    session.write_text_atomic(session_dir / session.READABLE_TRANSCRIPT, readable)
    session.write_text_atomic(session_dir / session.SUBTITLES, transcript.render_srt(segments))
    data = transcript.to_dict(segments, "parakeet", model, created)
    session.write_json_atomic(session_dir / session.TRANSCRIPT, data)
    session_log(session_dir, f"done: {len(segments)} segments")
    return len(segments)


def drop_raw_video(session_dir: Path) -> None:
    """Remove video.mkv once mixed.mp4 holds every one of its video packets:
    the same video twice doubles the folder (444 MB each on a 50-minute call)."""
    raw, out = session_dir / session.VIDEO, session_dir / session.MIXED_VIDEO
    try:
        src, dst = mixdown.video_packets(raw), mixdown.video_packets(out)
    except (subprocess.CalledProcessError, OSError) as e:  # only saves disk: never stop the transcript for it
        session_log(session_dir, f"kept {session.VIDEO}: couldn't count its packets ({e})")
        return
    if not mixdown.same_video(src, dst):
        session_log(session_dir, f"kept {session.VIDEO}: {src} video packets, {session.MIXED_VIDEO} has {dst}")
        return
    raw.unlink()
    session_log(session_dir, f"removed {session.VIDEO}: its {src} video packets are in {session.MIXED_VIDEO}")


def run_hook(cmd: str, session_dir: Path) -> None:
    log.info("on_stop: %s %s", cmd, session_dir)
    subprocess.Popen(shlex.split(cmd) + [str(session_dir)], start_new_session=True)


def finish(session_dir: Path, cfg: Config, get_engine: Callable[[], engine.Recognizer], status: StatusFn) -> None:
    """Bring one session folder to DONE. Raises on failure; caller logs/notifies."""
    names = set(os.listdir(session_dir))
    state = session.classify(names, cfg.transcription_enabled)
    if state is session.State.EMPTY:
        session_log(session_dir, "no audio or video on disk; nothing to do")
        if cfg.on_stop:
            run_hook(cfg.on_stop, session_dir)
        return
    meta = recover_meta(session_dir) if state is session.State.NEEDS_RECOVERY else session.read_meta(session_dir)
    has_audio = bool(session.audio_files(meta))
    if has_audio and not (session_dir / session.MIXED_AUDIO).exists():
        status("Mixing…")
        mixdown.mix_session(session_dir, meta)
        session_log(session_dir, f"wrote {session.MIXED_AUDIO}")
    if (session_dir / session.VIDEO).is_file() and not (session_dir / session.MIXED_VIDEO).exists():
        status("Building video…")
        mixdown.remux_video(session_dir, meta)
        session_log(session_dir, f"wrote {session.MIXED_VIDEO}")
        if not cfg.keep_raw_video:
            drop_raw_video(session_dir)
    transcribed = False
    if has_audio and cfg.transcription_enabled and not (session_dir / session.TRANSCRIPT).exists():
        status("Loading model…")
        recognize = get_engine()
        status(f"Transcribing {session_dir.name}…")
        n = transcribe(session_dir, meta, recognize, cfg.model, cfg.drop_fillers)
        transcribed = True
        notify("trailmix: transcript ready", f"{session_dir.name}: {n} segments", open_dir=session_dir)
    if cfg.on_stop and (transcribed or state is not session.State.DONE):
        run_hook(cfg.on_stop, session_dir)


def pending(cfg: Config, exclude: Path | None = None) -> list[Path]:
    return [
        d for d in session.list_sessions(cfg.recordings_dir)
        if d != exclude
        and session.classify(set(os.listdir(d)), cfg.transcription_enabled)
        not in (session.State.DONE, session.State.EMPTY)
    ]


def _trim_heap() -> None:
    """Hand freed memory back to the OS. After dropping the model, glibc kept
    ~550 MB of the 2.7 GB until malloc_trim (measured, fp32 v3)."""
    try:
        ctypes.CDLL("libc.so.6").malloc_trim(0)
    except (OSError, AttributeError) as e:  # not glibc: the memory is freed, just not returned yet
        log.debug("malloc_trim unavailable: %s", e)


class Worker:
    """Serial queue of sessions to finish, on one background thread.

    Stateful by necessity (a thread, a queue, and the loaded model). The
    model (~2.7 GB once used) is kept while sessions are queued and released
    when the queue is empty: reloading takes seconds, the tray runs all day.
    """

    def __init__(self, get_config: Callable[[], Config], status: StatusFn):
        self._get_config = get_config
        self._status = status
        self._queue: queue.Queue[Path] = queue.Queue()
        self._recognizer: engine.Recognizer | None = None
        self._lock = threading.Lock()
        threading.Thread(target=self._loop, daemon=True, name="trailmix-worker").start()

    def submit(self, session_dir: Path) -> None:
        self._queue.put(session_dir)

    def backlog(self) -> int:
        return self._queue.qsize()

    def engine(self) -> engine.Recognizer:
        with self._lock:
            if self._recognizer is None:
                cfg = self._get_config()
                log.info("loading transcription model %s…", cfg.model)
                self._recognizer = engine.load(engine.EngineSpec(cfg.model, cfg.quantization, cfg.providers))
                log.info("transcription model ready")
            return self._recognizer

    def release(self) -> None:
        """Drop the model until a session needs it again. A caller still holding
        the recognizer (a running transcription) keeps it alive until done."""
        with self._lock:
            if self._recognizer is None:
                return
            self._recognizer = None
        gc.collect()
        _trim_heap()
        log.info("transcription model unloaded")

    def _loop(self) -> None:
        while True:
            d = self._queue.get()
            try:
                finish(d, self._get_config(), self.engine, self._status)
            except Exception as e:  # noqa: BLE001 - worker thread must survive; logged and notified
                session_log(d, f"failed: {e}")
                notify("trailmix: processing failed", f"{d.name}, see {session.TRANSCRIPT_LOG}", open_dir=d)
            finally:
                if self._queue.empty():
                    self.release()
                self._status("")

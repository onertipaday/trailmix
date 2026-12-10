"""Command line entry point. With no subcommand, starts the tray."""

import argparse
import dataclasses
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import numpy as np

from trailmix import capture, config, doctor, duration, echo, engine, jobs, portal, recording, silence
from trailmix import log as logmod
from trailmix.log import log
from trailmix.notify import notify


def _print_status(text: str) -> None:
    if text:
        print(text, file=sys.stderr)


def _load_config(args: argparse.Namespace) -> config.Config:
    try:
        cfg = config.load()
    except config.ConfigError as e:
        raise SystemExit(f"config error: {e}") from None
    if getattr(args, "out", None):
        cfg = dataclasses.replace(cfg, recordings_dir=Path(args.out).expanduser())
    return cfg


def cmd_tray(args: argparse.Namespace) -> int:
    from trailmix import tray  # GTK import only when needed

    return tray.main(_load_config(args))


def cmd_record(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    cfg = dataclasses.replace(
        cfg,
        microphone=cfg.microphone and not args.no_mic,
        computer_audio=cfg.computer_audio and not args.no_system,
        video=args.video if args.video is not None else cfg.video,
    )
    user_s = duration.parse_duration(args.stop_after) if args.stop_after else None
    lock = recording.acquire_lock()
    _cleanup_stale_echo()
    limit = recording.limit_for(cfg, user_s)
    try:
        rec = recording.start(cfg)
    except (portal.PortalError, ValueError, RuntimeError) as e:
        print(f"not recording: {e}", file=sys.stderr)
        return 1
    stop = threading.Event()
    signal.signal(signal.SIGINT, lambda *_: stop.set())
    signal.signal(signal.SIGTERM, lambda *_: stop.set())
    signal.signal(signal.SIGUSR1, lambda *_: stop.set())  # `trailmix toggle`
    print(f"recording to {rec.dir} (Ctrl-C to stop)", file=sys.stderr)
    quiet = silence.SilenceState()
    window = cfg.stop_after_silence_minutes * 60
    while not stop.wait(0.5):
        check = recording.check_limit(limit, rec.elapsed())
        limit = check.limit
        if check.action is recording.LimitAction.STOP:
            log.info("time limit reached")
            break
        if (sound := rec.sound_seconds(window)) is not None:
            q = silence.check(quiet, time.monotonic(), *sound, window)
            quiet = q.state
            if q.action is not silence.SilenceAction.NONE:
                log.info("%s", silence.message(q.action, window))
            if q.action is silence.SilenceAction.STOP:
                break
        if problem := rec.problem():
            log.error("%s", problem)
            break
    rec.stop()
    lock.close()
    if args.no_process:
        return 0
    worker_engine = _lazy_engine(cfg)
    jobs.finish(rec.dir, cfg, worker_engine, _print_status)
    print(rec.dir)
    return 0


def cmd_toggle(args: argparse.Namespace) -> int:
    """Start or stop recording in the running tray (stop a `trailmix record`).
    Meant for a keyboard shortcut, so problems also go to a notification."""
    try:
        pid = recording.lock_holder()
    except ValueError as e:
        problem = str(e)
    else:
        if pid is not None:
            os.kill(pid, signal.SIGUSR1)
            return 0
        problem = "trailmix is not running: start it from the app grid"
    print(problem, file=sys.stderr)
    notify("trailmix", problem)
    return 1


def _lazy_engine(cfg: config.Config):
    cache: list[engine.Recognizer] = []

    def get() -> engine.Recognizer:
        if not cache:
            cache.append(engine.load(engine.EngineSpec(cfg.model, cfg.quantization, cfg.providers)))
        return cache[0]

    return get


def _cleanup_stale_echo() -> None:
    try:
        if ids := echo.remove_stale():
            log.warning("removed echo canceller left by a crashed run: module %s", ", ".join(ids))
    except Exception as e:  # noqa: BLE001 - best-effort cleanup, must not block startup
        log.warning("could not check for a stale echo canceller: %s", e)


def cmd_process(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    dirs = [Path(d).expanduser().resolve() for d in args.dirs] or jobs.pending(cfg)
    if not dirs:
        print("nothing pending", file=sys.stderr)
        return 0
    get = _lazy_engine(cfg)
    failed = 0
    for d in dirs:
        try:
            jobs.finish(d, cfg, get, _print_status)
        except Exception as e:  # noqa: BLE001 - one bad session must not stop the batch; counted in the exit code
            log.error("%s: %s", d, e)
            failed += 1
    return 1 if failed else 0


def cmd_doctor(args: argparse.Namespace) -> int:
    checks = doctor.run(_load_config(args))
    print(doctor.render(checks))
    return 0 if all(c.ok for c in checks) else 1


def cmd_download_model(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    engine.load(engine.EngineSpec(cfg.model, cfg.quantization, cfg.providers))
    print(f"{cfg.model}: ready")
    return 0


def cmd_choose_video(args: argparse.Namespace) -> int:
    try:
        r = portal.choose()
    except portal.PortalCancelled:
        print("cancelled; previous choice kept", file=sys.stderr)
        return 1
    print(f"will record this {r.label} (choice remembered)")
    return 0


def cmd_timer(args: argparse.Namespace) -> int:
    try:
        s = duration.parse_duration(args.duration)
    except ValueError as e:
        print(f"rejected: {e}.")
        return 1
    print(f"{args.duration} → {s:.1f} s · {duration.describe(s)} · {duration.clock(s)}")
    return 0


def levels(samples: np.ndarray) -> list[tuple[float, float]]:
    """(peak, rms) per channel in dBFS for an (n, channels) float array."""
    def db(x: np.ndarray) -> np.ndarray:
        return 20 * np.log10(np.maximum(x, 1e-9))

    peak = db(np.abs(samples).max(axis=0))
    rms = db(np.sqrt((samples.astype(np.float64) ** 2).mean(axis=0)))
    return list(zip(peak.tolist(), rms.tolist(), strict=False))


def cmd_mic(args: argparse.Namespace) -> int:
    cfg = _load_config(args)
    src = cfg.mic_source or capture.default_source()
    print(f"source: {src}")
    print(capture.pactl("get-source-volume", src).splitlines()[0])
    raw = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-f", "pulse", "-i", src,
         "-t", str(args.seconds), "-f", "f32le", "-ac", "2", "-ar", "48000", "-"],
        capture_output=True, check=True,
    ).stdout
    samples = np.frombuffer(raw, dtype=np.float32).reshape(-1, 2)
    print(f"captured {len(samples) / 48000:.2f} s")
    for ch, (peak, rms) in enumerate(levels(samples)):
        print(f"  channel {ch}: peak {peak:6.1f} dBFS   rms {rms:6.1f} dBFS")
    if max(p for p, _ in levels(samples)) < -60:
        print("near-silent: check the source, its mute state, and the input volume")
    return 0


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="trailmix", description=__doc__)
    p.add_argument("-v", "--verbose", action="store_true")
    sub = p.add_subparsers(dest="cmd")

    t = sub.add_parser("tray", help="menu-bar app (default)")
    t.add_argument("--out", help="recordings folder (overrides config)")
    t.set_defaults(fn=cmd_tray)

    r = sub.add_parser("record", help="record from the terminal until Ctrl-C or --stop-after")
    r.add_argument("--out", help="recordings folder (overrides config)")
    r.add_argument("--stop-after", help="70, 70m, 1:10, 1h10m, 90s")
    r.add_argument("--no-mic", action="store_true")
    r.add_argument("--no-system", action="store_true")
    r.add_argument("--video", action=argparse.BooleanOptionalAction, default=None,
                   help="also record a screen or window (default: capture.mode in config)")
    r.add_argument("--no-process", action="store_true", help="skip mix + transcript")
    r.set_defaults(fn=cmd_record)

    pr = sub.add_parser("process", help="mix/transcribe sessions (default: all pending)")
    pr.add_argument("dirs", nargs="*")
    pr.add_argument("--out", help="recordings folder (overrides config)")
    pr.set_defaults(fn=cmd_process)

    d = sub.add_parser("doctor", help="check tools, audio devices, folder, model")
    d.add_argument("--out")
    d.set_defaults(fn=cmd_doctor)

    m = sub.add_parser("mic", help="report microphone signal level")
    m.add_argument("--seconds", type=float, default=2.0)
    m.set_defaults(fn=cmd_mic)

    tm = sub.add_parser("timer", help="show how a Stop after duration is read")
    tm.add_argument("duration")
    tm.set_defaults(fn=cmd_timer)

    tg = sub.add_parser("toggle", help="start/stop recording in the running tray (for a keyboard shortcut)")
    tg.set_defaults(fn=cmd_toggle)

    cv = sub.add_parser("choose-video", help="pick the screen or window to record (remembered)")
    cv.set_defaults(fn=cmd_choose_video)

    dm = sub.add_parser("download-model", help="fetch the transcription model now")
    dm.set_defaults(fn=cmd_download_model)
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    logmod.setup(args.verbose)
    fn = getattr(args, "fn", cmd_tray)
    if not hasattr(args, "out"):
        args.out = None
    return fn(args)


if __name__ == "__main__":
    raise SystemExit(main())

"""`trailmix doctor`: is everything a recording needs actually there?"""

import os
import shutil
import subprocess
from collections.abc import Callable
from dataclasses import dataclass

from trailmix import capture, echo, engine
from trailmix.config import Config


@dataclass(frozen=True)
class Check:
    name: str
    ok: bool
    detail: str


def render(checks: list[Check]) -> str:
    width = max(len(c.name) for c in checks)
    return "\n".join(f"{'ok ' if c.ok else 'NO '} {c.name.ljust(width)}  {c.detail}" for c in checks)


def _safe(name: str, fn: Callable[[], Check]) -> Check:
    try:
        return fn()
    except Exception as e:  # noqa: BLE001 - any failure is reported as a failed check
        return Check(name, False, str(e))


def run(cfg: Config) -> list[Check]:
    def tools() -> Check:
        missing = [t for t in ("ffmpeg", "ffprobe", "pactl") if not shutil.which(t)]
        return Check("tools", not missing, "missing: " + ", ".join(missing) if missing else "ffmpeg, ffprobe, pactl")

    def opus() -> Check:
        encs = subprocess.run(["ffmpeg", "-hide_banner", "-encoders"], capture_output=True, text=True, check=False).stdout
        ok = "libopus" in encs
        return Check("ffmpeg libopus", ok, "available" if ok else "ffmpeg built without libopus")

    def server() -> Check:
        name = next((ln.split(":", 1)[1].strip() for ln in capture.pactl("info").splitlines()
                     if ln.startswith("Server Name")), "?")
        return Check("audio server", "PipeWire" in name or "PulseAudio" in name, name)

    def mic() -> Check:
        src = cfg.mic_source or capture.default_source()
        ok = src in capture.list_names("sources")
        state = "on" if cfg.microphone else "off in config"
        return Check("microphone", ok, f"{src} ({state})")

    def system() -> Check:
        sink = cfg.system_sink or capture.default_sink()
        ok = f"{sink}.monitor" in capture.list_names("sources")
        state = "on" if cfg.computer_audio else "off in config"
        return Check("computer audio", ok, f"{sink}.monitor ({state})")

    def folder() -> Check:
        d = cfg.recordings_dir
        target = d if d.exists() else d.parent
        ok = os.access(target, os.W_OK)
        return Check("recordings folder", ok, f"{d}" + ("" if ok else " (not writable)"))

    def model() -> Check:
        if not cfg.transcription_enabled:
            return Check("transcription model", True, "transcription disabled in config")
        cached = engine.is_cached(cfg.model, cfg.quantization)
        return Check("transcription model", cached,
                     f"{cfg.model}: " + ("cached" if cached else "not downloaded (run `trailmix download-model`)"))

    def stale_echo() -> Check:
        ids = echo.stale_module_ids()
        if ids:
            return Check("echo canceller", False, f"left over from a crash: module {', '.join(ids)}")
        auto = cfg.echo_cancellation == "auto"
        output = echo.output_info(cfg.system_sink or capture.default_sink()) if auto else None
        mic = echo.mic_info(cfg.mic_source or capture.default_source()) if auto else None
        d = echo.decide(cfg.echo_cancellation, output, mic)
        return Check("echo canceller", True, f"would be {'on' if d.on else 'off'} now ({d.reason})")

    def screencast() -> Check:
        from trailmix import portal

        v = portal.version()
        r = portal.load_remembered()
        chosen = f"remembered {r.label}" if r else "nothing chosen yet (picker on first use)"
        return Check("screen capture portal", v >= 4, f"ScreenCast v{v}; {chosen}"
                     + ("" if v >= 4 else " (v4+ needed to remember the choice)"))

    def encoder() -> Check:
        from trailmix import video

        enc = video.pick_encoder(cfg.codec)
        fallback = "" if enc.codec == cfg.codec else f" (no working {cfg.codec} encoder; falls back)"
        return Check("video encoder", True, f"{enc.element}: {enc.codec}{fallback}")

    video_checks = [("screen capture portal", screencast), ("video encoder", encoder)]
    return [_safe(n, f) for n, f in [
        ("tools", tools), ("ffmpeg libopus", opus), ("audio server", server), ("microphone", mic),
        ("computer audio", system), ("recordings folder", folder), ("transcription model", model),
        ("echo canceller", stale_echo), *video_checks,
    ]]

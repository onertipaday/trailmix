# trailmix for Linux

A Linux port of [trailmix](https://github.com/stephenturner/trailmix): record a meeting's microphone and computer audio as separate tracks, mix them, and write a transcript tagged `Mic` / `System`, entirely on-device. A tray icon is the whole UI.

The macOS original is Swift on ScreenCaptureKit, AVAudioEngine and Core ML, none of which exist on Linux, so this is a rewrite in Python on the Linux equivalents. It keeps the session layout, `meta.json` / `transcript.json` schemas, config keys, crash recovery and the `on_stop` hook.

| macOS original | Linux port |
|---|---|
| ScreenCaptureKit system audio | PipeWire/PulseAudio monitor of the output sink, via ffmpeg |
| AVAudioEngine mic + voice processing | PulseAudio source via ffmpeg; optional `module-echo-cancel` (WebRTC) |
| CAF tracks (survive `kill -9`) | Ogg/Opus tracks (same property: no index to finalize) |
| FluidAudio Parakeet TDT v2 (Core ML, English) | Parakeet TDT 0.6B **v3** int8 ONNX via [onnx-asr](https://github.com/istupakov/onnx-asr) + Silero VAD (multilingual, Italian included) |
| NSStatusItem menu bar | AyatanaAppIndicator3 tray (GTK 3) |
| `~/Library/Logs/trailmix.log` | `~/.local/state/trailmix/trailmix.log` |

**Not ported yet:** screen/window video (`mixed.mp4`). On Wayland that needs the xdg-desktop-portal ScreenCast picker; audio, transcript and tray come first.

## Requirements

Tested on Fedora 44, GNOME on Wayland, PipeWire 1.6, Python 3.14.

- PipeWire with `pipewire-pulseaudio` (or PulseAudio), `pactl`
- `ffmpeg` with libopus (`ffmpeg -encoders | grep opus`)
- `python3-gobject` and `libayatana-appindicator-gtk3`
- GNOME needs the AppIndicator extension (`gnome-shell-extension-appindicator`, enabled by default on Fedora) to show tray icons
- [`uv`](https://docs.astral.sh/uv/)
- `notify-send` (libnotify) for notifications; optional

Fedora: `sudo dnf install ffmpeg-free python3-gobject libayatana-appindicator-gtk3 gnome-shell-extension-appindicator pulseaudio-utils libnotify`

## Install

```sh
git clone -b linux https://github.com/onertipaday/trailmix.git
cd trailmix/linux
make test               # creates .venv (system Python + system PyGObject) and runs the suite
make doctor             # checks tools, audio devices, folder, model
uv run trailmix download-model   # Parakeet v3 int8 + VAD into ~/.cache/huggingface, once (~0.64 GB)
make install            # ~/.local/bin/trailmix + app-grid entry
make autostart          # optional: start at login
```

The venv is created on `/usr/bin/python3` with `--system-site-packages` because PyGObject and the AppIndicator typelibs come from the distribution, not PyPI. That is the usual arrangement for GTK apps, and it ties the venv to the system Python's minor version: after a Fedora upgrade that moves `/usr/bin/python3` to a new minor version (say 3.14 to 3.15), the installed `trailmix` stops starting until you run `make install` (or `make venv`) again in this folder. The Makefile notices the version change and rebuilds the venv by itself.

## Use

Launch **trailmix** from the app grid (or run `trailmix`). The microphone icon in the top bar is the app.

- **Start / Stop recording.** Sources are locked while recording.
- **Computer audio / Microphone** toggle independently and are saved to the config.
- **Stop after**: presets, *Custom…* (`70`, `70m`, `1:10`, `1h10m`; a bare number is minutes). The value is the recording's *total* length. While recording, *Add 15 minutes* / *Add 1 hour* push the end back. The remaining time shows next to the icon, with a notification 5 minutes before the end. Even with no limit, recordings stop after `max_recording_hours` (8 by default; an explicit *Add…* lifts it).
- **Open / Change recordings folder…**
- **Download transcription model** appears only while the model is not cached.

After stopping, the tracks are mixed, then transcribed in a serial background queue; a notification with *Open folder* fires when the transcript is ready. Unfinished sessions (including ones from a crash) are resumed on next launch or with `trailmix process`.

### From the terminal

```sh
trailmix record --stop-after 90s     # Ctrl-C stops early; then mixes and transcribes
trailmix record --no-mic --out /tmp/scratch
trailmix process                     # finish every pending session
trailmix process ~/Trailmix/2026.11.30-1415
trailmix doctor
trailmix mic --seconds 3             # peak/RMS of the mic: silent capture shows up here
trailmix timer 1h10m                 # how a duration is read
```

Only one recorder runs at a time (tray or `record`), enforced by a lock in `~/.local/state/trailmix/`.

## Session folder

`~/Trailmix/<yyyy.MM.dd-HHmm>/`

| File | Contents |
|---|---|
| `mic.ogg` | the microphone (Opus mono 64 kb/s) |
| `system.ogg` | everything played to the output device (Opus stereo 96 kb/s) |
| `mixed.m4a` | both tracks aligned by start offset, AAC |
| `transcript.md.txt` | readable transcript |
| `transcript.json` | segments with `speaker` (`mic`/`system`), `start_ms`, `end_ms`, `text`; written last, so its presence means "done" |
| `transcript.log` | what happened during processing |
| `meta.json` | `started`, `ended`, `duration_seconds`, `files`, `start_offset_ms`, `sources` (`recovered: true` if rebuilt after a crash) |
| `capture.log` | ffmpeg's log; the per-track start times are read from it |

**Offsets.** Both sources are captured by one ffmpeg process, which stamps each input with the wallclock time it opened (typically 50-120 ms apart). Those differences are stored as `start_offset_ms` and applied in the mix and the transcript.

**Crashes.** Ogg is written page by page (flushed at least every second), so the tracks survive `kill -9` or a power loss. If trailmix itself is killed, the kernel sends ffmpeg SIGINT (`PR_SET_PDEATHSIG`), and ffmpeg closes the files cleanly instead of recording forever. On next launch the session gets a rebuilt `meta.json` (offsets recovered from `capture.log`), a mix and a transcript.

### What "computer audio" captures

The monitor of the default output sink (or `audio.system_sink`): everything any app plays to that device, including notification sounds. Audio sent to a different device (e.g. HDMI while the headset is default) is not captured. Notification sounds played to that device are recorded too.

### Echo

With speakers instead of headphones, the mic picks up the far side of a call and the transcript says it twice. `"echo_cancellation": true` loads PipeWire's `module-echo-cancel` (WebRTC AEC) for the duration of the recording. The mic is recorded from the canceller, the default output is pointed at the canceller's sink, and streams playing on the default output are moved there so it has a reference. On stop, everything is moved back and the module unloaded; a canceller left behind by a crash is removed on next start. Off by default: with headphones there is no echo to cancel, and the canceller also processes the mic signal.

## Config

Optional, `~/.config/trailmix/config.json`. Menu changes are written back, preserving keys you've added.

```json
{
  "recordings_dir": "~/Trailmix",
  "sources": { "computer_audio": true, "microphone": true },
  "audio": { "mic_source": null, "system_sink": null },
  "transcription": {
    "enabled": true,
    "engine": "parakeet",
    "model": "nemo-parakeet-tdt-0.6b-v3",
    "quantization": "int8",
    "providers": ["CPUExecutionProvider"]
  },
  "echo_cancellation": false,
  "max_recording_hours": 8,
  "on_stop": "my-hook"
}
```

- `audio.mic_source` / `audio.system_sink`: PulseAudio names (`pactl list short sources|sinks`); `null` follows the current defaults at the moment recording starts.
- `transcription.model`: any onnx-asr model id. The default `nemo-parakeet-tdt-0.6b-v3` is multilingual (European languages, Italian included) and detects the language per segment; `nemo-parakeet-tdt-0.6b-v2` is the English-only model upstream uses.
- `transcription.quantization`: `"int8"` (default, ~0.64 GB) or `"fp32"` (full precision; ~2.4 GB download measured for v2). On synthetic English and Italian test sentences v3 int8 was word-accurate; check it on your own audio if accuracy matters more than size.
- `transcription.providers`: onnxruntime execution providers. CUDA needs `uv sync --extra gpu` and a matching CUDA/cuDNN runtime; CPU is fast enough for this: once loaded (a few seconds for v3 int8; longer the first time, while it is read from disk), a 25 s session transcribes in a few seconds on a laptop CPU. v3 int8 peaked at ~1.2 GB of RAM in a test run.
- `on_stop`: command run with the session folder as its last argument, after the transcript is written (or after the mix if transcription is off).
- `max_recording_hours`: `0` removes the backstop.

## Development

```sh
make test          # 46 tests: pure functions + real-ffmpeg mix/recovery on synthetic tones, ~1 s
make run OUT=/tmp/scratch          # tray against a scratch folder
make record OUT=/tmp/scratch STOP_AFTER=30s
```

Layout: pure logic (`duration`, `config`, `session`, `transcript`, command builders in `capture`/`mixdown`/`echo`) is unit-tested; I/O sits in thin functions at the bottom of each module and in `jobs`, `recording`, `tray`, `cli`. Live capture was tested end to end against PipeWire null sinks playing synthesized speech; there is no automated test that needs a real microphone.

## License

[FSL-1.1-MIT](../LICENSE), as upstream.

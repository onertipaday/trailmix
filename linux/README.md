# trailmix for Linux

Record a meeting or webinar and get a transcript, entirely on your machine. A tray icon is the whole UI: pick your sources (microphone, computer audio, optionally a screen or a window), press *Start recording*, and when you stop you get:

- the microphone and the computer audio as **separate tracks**, plus a mix of both;
- a **transcript** tagged with who spoke: `Mic` (you) or `System` (everyone else);
- with video on, an **MP4** of the screen or window with the mixed audio.

Nothing leaves the machine: capture goes through PipeWire, transcription runs locally with Parakeet TDT 0.6B v3 (multilingual, Italian included). This is a Linux port of [trailmix](https://github.com/stephenturner/trailmix) for macOS, rewritten in Python; it keeps the original's session folder layout, file formats, config keys, crash recovery and `on_stop` hook.

## Quick start

```sh
sudo dnf install ffmpeg-free python3-gobject libayatana-appindicator-gtk3 \
                 gnome-shell-extension-appindicator pulseaudio-utils libnotify   # Fedora
git clone -b linux https://github.com/onertipaday/trailmix.git
cd trailmix/linux
make test                         # creates .venv and runs the test suite
make doctor                       # checks tools, audio devices, folder, model
uv run trailmix download-model    # transcription model, once (~0.64 GB)
make install                      # `trailmix` command + app-grid entry
```

Then launch **trailmix** from the app grid. Details below.

## Status

Tested on Fedora 44, GNOME on Wayland, PipeWire 1.6, Python 3.14, Intel graphics:

- audio capture, mixing and transcription, on virtual devices playing synthesized speech and on a real microphone;
- recovery after `kill -9` (tracks kept, offsets rebuilt from the logs);
- screen and window video, first pick and restored pick, encoded with `vah265enc` (VA-API HEVC);
- echo cancellation with laptop speakers: the far side removed from the mic track, but your voice garbled while the far side talks (see [Echo](#echo));
- echo "auto" mode's choice on this laptop: off for the USB headset and a Bluetooth headset; with the built-in speaker or HDMI, on for the built-in mic and off for a USB webcam mic;
- a real 50-minute call in Italian (USB headset, screen video): tracks aligned in the mix, no drift, transcript readable;
- stop on silence: replayed on that call's tracks, and live on virtual devices.

Not tested yet: KDE Plasma or other portal backends; X11 sessions; the NVIDIA and software (`x264enc`) encoders in a live recording.

## Requirements

- PipeWire with `pipewire-pulseaudio` (or PulseAudio), `pactl`
- `ffmpeg` with libopus (`ffmpeg -encoders | grep opus`)
- For video: `xdg-desktop-portal` with a ScreenCast backend (GNOME: `xdg-desktop-portal-gnome`), GStreamer 1.22+ with `pipewiresrc` and an H.265/H.264 encoder (`gstreamer1-plugins-bad-free` for VA-API `vah265enc`; `nvh265enc` for NVIDIA; `x264enc` as the software fallback)
- `python3-gobject` and `libayatana-appindicator-gtk3`
- GNOME needs the AppIndicator extension (`gnome-shell-extension-appindicator`, enabled by default on Fedora) to show tray icons
- [`uv`](https://docs.astral.sh/uv/)
- `notify-send` (libnotify) for notifications; optional

## Install notes

The [quick start](#quick-start) is the whole install. `make install` puts a `trailmix` symlink in `~/.local/bin` and an entry in the app grid; `make autostart` also starts the tray at login; `make uninstall` removes all of them. The model (Parakeet v3 fp32 + Silero VAD) is cached in `~/.cache/huggingface` and loaded from `~/.cache/trailmix/models`, a folder of hard links to those files (no second copy): onnxruntime older than 1.32, such as Fedora's `python3-onnxruntime`, refuses the Hugging Face cache's own layout.

The venv is created on `/usr/bin/python3` with `--system-site-packages` because PyGObject and the AppIndicator typelibs come from the distribution, not PyPI. That is the usual arrangement for GTK apps, and it ties the venv to the system Python's minor version: after a Fedora upgrade that moves `/usr/bin/python3` to a new minor version (say 3.14 to 3.15), the installed `trailmix` stops starting until you run `make install` (or `make venv`) again in this folder. The Makefile notices the version change and rebuilds the venv by itself.

**RPM (Fedora).** `make rpm` builds a package from the committed HEAD (`git archive`, so uncommitted changes are left out), versioned `0.1.0^<commit date>git<short hash>`; `RELEASE=2` rebuilds the same commit. It installs a venv in `/opt/trailmix` and `/usr/bin/trailmix`, takes onnxruntime and numpy from Fedora (`python3-onnxruntime`, for when PyPI has no onnxruntime wheels for the system Python) and requires the Python it was built for, so a Fedora Python upgrade calls for a rebuild. The spec is `packaging/trailmix.spec`; building needs `rpm-build`, `uv` and network access (uv downloads the pinned wheels).

## Use

Launch **trailmix** from the app grid (or run `trailmix`). The microphone icon in the top bar is the app.

- **Start / Stop recording.** Sources are locked while recording. From a keyboard shortcut: bind `trailmix toggle` (GNOME: Settings › Keyboard › View and Customize Shortcuts › Custom Shortcuts); it starts or stops the tray's recording, or stops a `trailmix record`.
- **Computer audio / Microphone** toggle independently and are saved to the config.
- **Echo cancellation**: *Auto* (default), *On* or *Off*; see [Echo](#echo). While recording, the status line shows what was chosen.
- **Video capture**: *None* or a screen/window. GNOME's own picker chooses which; trailmix never sees the window list. The choice is remembered (portal restore token), so later recordings start without the picker; *Choose screen or window…* picks again. A remembered window can't be restored once its app has restarted, and then the picker comes back.
- **Stop after**: presets, *Custom…* (`70`, `70m`, `1:10`, `1h10m`; a bare number is minutes). The value is the recording's *total* length. While recording, *Add 15 minutes* / *Add 1 hour* push the end back. The remaining time shows next to the icon, with a notification 5 minutes before the end. Even with no limit, recordings stop after `max_recording_hours` (8 by default; an explicit *Add…* lifts it).
- **Stop on silence**: when the call has ended but the recording hasn't, trailmix notices. With less than 10 s of sound in 10 minutes (both tracks together), a notification says the recording stops in 2 minutes; any sound in the meantime cancels it. It applies only after the recording has had a minute of sound, so a recording started in a call's lobby waits. `stop_after_silence_minutes` sets the 10 (0 turns it off).
- **Open / Change recordings folder…**
- **Recent recordings**: the last five sessions, newest first, with their length (*pending* until processed); each opens its transcript or its folder.
- **Download transcription model** appears only while the model is not cached.

After stopping, the tracks are mixed, then transcribed in a serial background queue (the model is loaded for it and unloaded when the queue is empty: the tray goes back from ~2.3 GB to ~0.1 GB, and the next load takes ~2-3 s); a notification with *Open folder* fires when the transcript is ready. It is a banner only (transient), not kept in GNOME's notification list; the tray's *Recent recordings* gets you there later. Unfinished sessions (including ones from a crash) are resumed on next launch or with `trailmix process`.

### From the terminal

```sh
trailmix record --stop-after 90s     # Ctrl-C stops early; then mixes and transcribes
trailmix record --no-mic --out /tmp/scratch
trailmix record --video --stop-after 30m   # with the screen/window (picker on first use)
trailmix choose-video                # pick the screen or window to record (remembered)
trailmix toggle                      # start/stop the running tray's recording (for a keyboard shortcut)
trailmix process                     # finish every pending session
trailmix process ~/Trailmix/2026.11.30-1415
trailmix doctor
trailmix mic --seconds 3             # peak/RMS of the mic: silent capture shows up here
trailmix timer 1h10m                 # how a duration is read
```

Only one recorder runs at a time (tray or `record`), enforced by a lock in `~/.local/state/trailmix/`; the lock file holds its PID, which `toggle` signals (SIGUSR1).

## Session folder

`~/Trailmix/<yyyy.MM.dd-HHmm>/`

| File | Contents |
|---|---|
| `mic.ogg` | the microphone (Opus mono 64 kb/s) |
| `system.ogg` | everything played to the output device (Opus stereo 96 kb/s) |
| `mixed.m4a` | both tracks aligned by start offset, AAC 96 kb/s |
| `transcript.md.txt` | readable transcript, one paragraph per speaker turn: a pause over 3 s, or a turn over a minute, starts a new one (on a 50-minute call: 432 segments, 218 paragraphs) |
| `mixed.srt` | the transcript as subtitles on the recording's timeline, `Mic:`/`System:` on each cue; named after `mixed.mp4`/`mixed.m4a` so players that look for same-name subtitles (mpv, checked) show them. Long segments are cut into cues of up to 80 characters, timed by length (approximate within a segment) |
| `transcript.json` | segments with `speaker` (`mic`/`system`), `start_ms`, `end_ms`, `text`; written last, so its presence means "done" |
| `transcript.log` | what happened during processing |
| `meta.json` | `started`, `ended`, `duration_seconds`, `files`, `start_offset_ms`, `sources` (`recovered: true` if rebuilt after a crash) |
| `video.mkv` | the screen or window as recorded (HEVC, or H.264 when no HEVC encoder works); readable after a crash. Removed once `mixed.mp4` is written and holds as many video packets (`capture.keep_raw_video` keeps it) |
| `mixed.mp4` | `video.mkv` + `mixed.m4a`, streams copied (no re-encode), video placed at its offset; HEVC tagged `hvc1` |
| `capture.log` | ffmpeg's log; the per-track start times are read from it |
| `video.log` | encoder used and the wallclock time of the first video frame |

**Offsets.** Both audio sources are captured by one ffmpeg process, which stamps each input with the wallclock time it opened (typically 50-120 ms apart); the video pipeline stamps its first frame on the same clock. The differences are stored as `start_offset_ms` (relative to whichever track started first) and applied in the mix, the video and the transcript.

**Video.** The portal hands trailmix a PipeWire stream of the chosen monitor or window (cursor drawn in). GStreamer converts it to the configured frame rate and encodes it with the first encoder that works at runtime: `vah265enc` (Intel/AMD VA-API, leaves a discrete GPU idle), then `nvh265enc`, then the H.264 equivalents, then `x264enc` in software. There is no red capture outline as on macOS: Wayland doesn't let an app draw over other apps' windows. GNOME shows its own screen-sharing indicator in the top bar instead. Computer audio is always the whole output device, whatever the video shows.

**Crashes.** Ogg and Matroska are both written incrementally (flushed at least every second), so the tracks survive `kill -9` or a power loss. If trailmix itself is killed, the kernel sends ffmpeg SIGINT (`PR_SET_PDEATHSIG`), and ffmpeg closes the files cleanly instead of recording forever. The video pipeline lives inside trailmix and ends with it; the portal session closes with trailmix's D-Bus connection. On next launch the session gets a rebuilt `meta.json` (offsets recovered from `capture.log` and `video.log`), a mix, `mixed.mp4` and a transcript.

### What "computer audio" captures

The monitor of the default output sink (or `audio.system_sink`): everything any app plays to that device, including notification sounds. Audio sent to a different device (e.g. HDMI while the headset is default) is not captured.

### Echo

With speakers instead of headphones, the mic picks up the far side of a call and the transcript says it twice. Echo cancellation loads PipeWire's `module-echo-cancel` (WebRTC AEC) for the duration of the recording. The mic is recorded from the canceller, the default output is pointed at the canceller's sink, and streams playing on the default output are moved there so it has a reference. On stop, everything is moved back and the module unloaded; a canceller left behind by a crash is removed on next start.

`"echo_cancellation"` is `"auto"` (default), `true` or `false`. In auto mode trailmix looks, when you press Start, at the output the call will play on (`audio.system_sink`, or the default output) and at the mic, and asks PipeWire what they are:

| PipeWire reports | Example | Canceller |
|---|---|---|
| output port type Headphones / Headset, or form factor headset / headphone | a USB headset, headphones on the jack | off: nothing comes out into the room |
| output port type Speaker / HDMI, or form factor speaker / tv, **and** the mic on the same device | laptop speakers with the built-in mic, a USB speakerphone | on |
| speakers as above, but the mic is a separate device | laptop speakers with a USB webcam or USB mic | off |
| nothing that says either way | virtual sinks, devices that report neither | off; set `true` if the mic hears the speakers |

"Same device" means the same PipeWire `device.name` (the sound card). The output's port type is checked first, so headphones on the laptop's jack count as headphones even though it is the same sound card as the speakers. HDMI outputs belong to the laptop's card, so monitor speakers with the built-in mic count as the same device (not measured). The choice, with the reason, goes in `transcript.log` in the session folder; `trailmix doctor` shows what auto would choose right now. It is made once per recording: switching from headset to speakers in the middle of a call doesn't switch the canceller on. Bluetooth devices haven't been tested. A configured `audio.mic_source` that doesn't exist stops the recording before it starts (with the canceller on it would otherwise record silence).

Why the mic matters, measured on the test laptop (speakers at 60%, a synthetic voice as the far side, transcribed with the default model):

| | far-side words in the raw mic's transcript | your sentence alone, canceller on | your sentence while the far side talks, raw / canceller on |
|---|---|---|---|
| built-in mic | 80 of 106 | | |
| USB webcam mic (C920) | 0 of 106 | 19 of 20 words | 32 of 40 / 2 of 40 |

The built-in mic sits next to the speakers and, without the canceller, would put most of the far side into your transcript (the canceller itself wasn't measured on it). On the webcam mic the canceller takes the far side down from about −53 to −88 dBFS, but there it was already too quiet for the transcriber to pick up, so the canceller only costs: while the far side is talking it suppresses your voice too, and what you say over them comes out garbled. Turning off WebRTC's noise suppression and gain control (13 of 40) or using its mobile mode (0 of 40) doesn't fix that (these three ran side by side on the same take; in a separate run with trailmix's own canceller alone, the first reading over the far side was garbled and the second came through mostly intact); the suppression is part of the echo canceller. Talking over the far side with the built-in mic and the canceller on hasn't been measured, but the same suppression applies.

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
    "quantization": "fp32",
    "drop_fillers": true,
    "providers": ["CPUExecutionProvider"]
  },
  "capture": { "mode": "none", "fps": 30, "codec": "hevc", "keep_raw_video": false },
  "echo_cancellation": "auto",
  "max_recording_hours": 8,
  "stop_after_silence_minutes": 10,
  "on_stop": "my-hook"
}
```

- `audio.mic_source` / `audio.system_sink`: PulseAudio names (`pactl list short sources|sinks`); `null` follows the current defaults at the moment recording starts.
- `transcription.model`: any onnx-asr model id. The default `nemo-parakeet-tdt-0.6b-v3` is multilingual (European languages, Italian included) and detects the language per segment; `nemo-parakeet-tdt-0.6b-v2` is the English-only model upstream uses.
- `transcription.quantization`: `"fp32"` (default, full precision, ~2.5 GB) or `"int8"` (~0.67 GB). Measured with v3 on Italian speech: on a 50-minute call int8 transcribed 7-9% fewer words than fp32, mostly dropped words; on 150 words read aloud through a headset the word error rate was 12.0% (fp32) vs 13.3% (int8). On a 5-minute clip (20-core laptop CPU) int8 was ~20% faster (27 s vs 32.5 s) and peaked at 2.3 GB of RAM vs 3.4 GB. Both models sometimes transcribe short Italian backchannels as English ("Yeah", "See").
- `transcription.drop_fillers`: `true` (default) removes segments made only of fillers ("Yeah", "Okay", "Mm-hmm", "Uh", "See"...); the number removed goes to `transcript.log`. Parakeet picks the language per segment, so short Italian backchannels often come out as English fillers: on a 50-minute Italian call this removed 113 of 547 segments, all fillers, and kept the short real replies ("Sì, sì", "No", "Perfetto", "Va bene"). "Yes", "no", "so" and "sure" are kept: they can be answers. Canary 1B v2, which onnx-asr can force to Italian, removed the fillers at the source but made content errors Parakeet did not ("melo" → "mail", an invented phrase) and was 2.6× slower, so it is not used.
- `transcription.providers`: onnxruntime execution providers. CUDA needs `uv sync --extra gpu` and a matching CUDA/cuDNN runtime; CPU is fast enough for this: once loaded (2-3 s for v3 fp32; longer the first time, while it is read from disk), 5 minutes of speech transcribes in about 30 s on a laptop CPU.
- `on_stop`: command run with the session folder as its last argument, after the transcript is written (or after the mix if transcription is off).
- `capture.mode`: `none` or `screen`. Which screen or window is not config: it is the portal's remembered choice (`~/.local/state/trailmix/screencast.json`).
- `capture.fps`: 1-60, default 30. `capture.codec`: `hevc` (default; about half the size of H.264, but some players, e.g. Windows without the HEVC extension, can't open it) or `h264`.
- `capture.keep_raw_video`: `false` (default) removes `video.mkv` after `mixed.mp4` is built and found to hold the same number of video packets; it is the same video, so keeping both doubles the folder (444 MB each on a 50-minute call). `true` keeps it. Only the session just processed is affected, never older ones.
- `max_recording_hours`: `0` removes the backstop.
- `stop_after_silence_minutes`: the quiet window before the 2-minute warning; `0` turns the stop on silence off. "Sound" is a 100 ms frame above -45 dBFS RMS, measured by a second, light ffmpeg reading the same sources at 8 kHz; the recording itself is untouched. On a 50-minute call every 10-minute window held at least 451 s of sound; after the call ended, a median of 0.6 s (at most 22 s: typing, a notification chime). Replayed on that recording it would have stopped at 32.8 minutes instead of 49.7.

## How it maps to the macOS original

The original is Swift on ScreenCaptureKit, AVAudioEngine and Core ML, none of which exist on Linux, so this is a rewrite on the Linux equivalents:

| macOS original | Linux port |
|---|---|
| ScreenCaptureKit system audio | PipeWire/PulseAudio monitor of the output sink, via ffmpeg |
| AVAudioEngine mic + voice processing | PulseAudio source via ffmpeg; optional `module-echo-cancel` (WebRTC) |
| CAF tracks (survive `kill -9`) | Ogg/Opus tracks (same property: no index to finalize) |
| FluidAudio Parakeet TDT v2 (Core ML, English) | Parakeet TDT 0.6B **v3** ONNX (fp32 by default) via [onnx-asr](https://github.com/istupakov/onnx-asr) + Silero VAD (multilingual, Italian included) |
| ScreenCaptureKit video, `SCRecordingOutput` | xdg-desktop-portal ScreenCast (GNOME's picker) → PipeWire → GStreamer, HEVC on VA-API/NVENC |
| NSStatusItem menu bar | AyatanaAppIndicator3 tray (GTK 3) |
| `~/Library/Logs/trailmix.log` | `~/.local/state/trailmix/trailmix.log` |

## Development

```sh
make test          # 131 tests: pure functions, real-ffmpeg mix/recovery, real-GStreamer video on a test pattern, child cleanup; ~9 s
make lint          # ruff, pinned in the dev group
make rpm           # RPM from the committed HEAD (see Install notes)
make run OUT=/tmp/scratch          # tray against a scratch folder
make record OUT=/tmp/scratch STOP_AFTER=30s
```

Layout: decisions are pure functions with unit tests (`duration`, `config`, `session`, `transcript`, the command builders in `capture`/`mixdown`/`echo`, and in `recording` the audio plan, the time-limit check and `meta.json`). I/O sits in thin functions at the bottom of each module and in `jobs`, `tray`, `cli`; the few stateful classes each own an OS resource (ffmpeg process, GStreamer pipeline, portal session, worker thread, GTK tray). Live capture was tested end to end against PipeWire null sinks playing synthesized speech; there is no automated test that needs a real microphone.

## License

[FSL-1.1-MIT](../LICENSE), as upstream.

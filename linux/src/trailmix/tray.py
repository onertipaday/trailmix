"""Tray menu (AyatanaAppIndicator3 + GTK 3). On GNOME this needs the
AppIndicator/KStatusNotifierItem extension, which Fedora ships enabled.

The menu is rebuilt when the state changes (idle <-> recording, config
edits); the status row and the label next to the icon are updated in place
once a second so an open menu is not torn down under the pointer.
"""

import dataclasses
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from pathlib import Path

import gi

gi.require_version("Gtk", "3.0")
gi.require_version("AyatanaAppIndicator3", "0.1")
from gi.repository import AyatanaAppIndicator3 as AppIndicator
from gi.repository import GLib, Gtk

from trailmix import config, duration, echo, engine, jobs, portal, recording, session, silence
from trailmix.log import log
from trailmix.notify import notify

ICON_IDLE = "audio-input-microphone-symbolic"
ICON_RECORDING = "media-record"
RECENT = 5  # sessions in the Recent recordings submenu
PRESETS = [("15 minutes", 900), ("30 minutes", 1800), ("1 hour", 3600), ("2 hours", 7200)]


class Tray:
    """GUI state lives here and is touched only on the GTK main thread."""

    def __init__(self, cfg: config.Config):
        self.cfg = cfg
        self.rec: recording.Recording | None = None
        self.limit = recording.limit_for(cfg, None)  # of the running recording
        self.silence = silence.SilenceState()  # of the running recording
        self.next_limit_s: float | None = None  # "Stop after" chosen while idle
        self.worker_status = ""
        self.model_cached = self._check_model()
        self.worker = jobs.Worker(lambda: self.cfg, self._status_from_thread)

        self.ind = AppIndicator.Indicator.new("trailmix", ICON_IDLE, AppIndicator.IndicatorCategory.APPLICATION_STATUS)
        self.ind.set_status(AppIndicator.IndicatorStatus.ACTIVE)
        self.ind.set_title("trailmix")
        self.status_item = Gtk.MenuItem(label="Idle")
        self.rebuild()
        GLib.timeout_add_seconds(1, self.tick)
        for sig in (signal.SIGINT, signal.SIGTERM):
            GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, sig, self.quit)
        GLib.unix_signal_add(GLib.PRIORITY_DEFAULT, signal.SIGUSR1, self.toggle)

        for d in jobs.pending(cfg):
            log.info("resuming %s", d.name)
            self.worker.submit(d)

    # --- menu ----------------------------------------------------------------

    def rebuild(self) -> None:
        menu = Gtk.Menu()
        recording_now = self.rec is not None
        self.status_item = Gtk.MenuItem(label=self._status_text())
        self.status_item.set_sensitive(False)
        menu.append(self.status_item)

        if recording_now:
            menu.append(self._item("Stop recording", self.stop))
        else:
            menu.append(self._item("Start recording", self.start))
        menu.append(Gtk.SeparatorMenuItem())

        menu.append(self._check("Computer audio", self.cfg.computer_audio, "sources.computer_audio", recording_now))
        menu.append(self._check("Microphone", self.cfg.microphone, "sources.microphone", recording_now))
        echo_item = Gtk.MenuItem(label="Echo cancellation")
        echo_item.set_submenu(self._echo_menu(recording_now))
        menu.append(echo_item)
        video_item = Gtk.MenuItem(label="Video capture")
        video_item.set_submenu(self._video_menu(recording_now))
        menu.append(video_item)
        stop_after = Gtk.MenuItem(label="Stop after")
        stop_after.set_submenu(self._stop_after_menu())
        menu.append(stop_after)
        menu.append(Gtk.SeparatorMenuItem())

        menu.append(self._item("Open recordings folder", self.open_folder))
        recent = Gtk.MenuItem(label="Recent recordings")
        recent.set_submenu(self._recent_menu())
        menu.append(recent)
        menu.append(self._item("Change recordings folder…", self.change_folder, sensitive=not recording_now))
        if self.cfg.transcription_enabled and not self.model_cached:
            menu.append(self._item("Download transcription model", self.download_model))
        menu.append(Gtk.SeparatorMenuItem())
        menu.append(self._item("Quit trailmix", lambda *_: self.quit()))
        menu.show_all()
        self.ind.set_menu(menu)
        self.ind.set_icon_full(ICON_RECORDING if recording_now else ICON_IDLE,
                               "recording" if recording_now else "idle")
        self.tick()

    def _echo_menu(self, locked: bool) -> Gtk.Menu:
        sub = Gtk.Menu()
        group: list[Gtk.RadioMenuItem] = []
        labels = {"auto": "Auto (on for speakers, off for headphones)", "on": "On", "off": "Off"}
        for mode in config.ECHO_MODES:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group[0] if group else None, labels[mode])
            group.append(item)
            item.set_active(self.cfg.echo_cancellation == mode)
            item.set_sensitive(not locked)  # decided at Start, fixed for the recording
            item.connect("toggled", self._on_echo_toggled, mode)
            sub.append(item)
        return sub

    def _on_echo_toggled(self, item: Gtk.RadioMenuItem, mode: str) -> None:
        if item.get_active():
            self.save_config({"echo_cancellation": config.echo_config_value(mode)})

    def _video_menu(self, locked: bool) -> Gtk.Menu:
        sub = Gtk.Menu()
        remembered = portal.load_remembered()
        screen_label = f"Remembered {remembered.label}" if remembered else "Screen or window (asks once)"
        none = Gtk.RadioMenuItem.new_with_label_from_widget(None, "None (audio only)")
        screen = Gtk.RadioMenuItem.new_with_label_from_widget(none, screen_label)
        (screen if self.cfg.video else none).set_active(True)
        for item, mode in ((none, "none"), (screen, "screen")):
            item.set_sensitive(not locked)  # can't change sources mid-recording
            item.connect("toggled", self._on_video_toggled, mode)
            sub.append(item)
        sub.append(Gtk.SeparatorMenuItem())
        sub.append(self._item("Choose screen or window…", self.choose_video, sensitive=not locked))
        return sub

    def _on_video_toggled(self, item: Gtk.RadioMenuItem, mode: str) -> None:
        if item.get_active():
            self.save_config({"capture.mode": mode})

    def choose_video(self, *_: object) -> None:
        try:
            r = portal.choose()
        except portal.PortalCancelled:
            return
        except Exception as e:  # noqa: BLE001 - GTK handler: report, keep the tray alive
            log.exception("screen picker failed")
            notify("trailmix: can't capture the screen", str(e))
            return
        if not self.cfg.video:
            self.save_config({"capture.mode": "screen"})
        else:
            self._rebuild_later()
        log.info("video source chosen: %s", r.label)

    def _stop_after_menu(self) -> Gtk.Menu:
        sub = Gtk.Menu()
        if self.rec:
            sub.append(self._item("Add 15 minutes", lambda *_: self.extend(900)))
            sub.append(self._item("Add 1 hour", lambda *_: self.extend(3600)))
            sub.append(Gtk.SeparatorMenuItem())
        current = self.limit.user_s if self.rec else self.next_limit_s
        elapsed = self.rec.elapsed() if self.rec else 0.0
        group: list[Gtk.RadioMenuItem] = []
        for label, secs in [("Off", None), *PRESETS]:
            item = Gtk.RadioMenuItem.new_with_label_from_widget(group[0] if group else None, label)
            group.append(item)
            item.set_active(current == secs)
            # Limits shorter than what's already recorded make no sense.
            item.set_sensitive(secs is None or secs > elapsed)
            item.connect("toggled", self._on_limit_toggled, secs)
            sub.append(item)
        sub.append(self._item("Custom…", self.custom_limit))
        return sub

    def _on_limit_toggled(self, item: Gtk.RadioMenuItem, seconds: float | None) -> None:
        if item.get_active():
            self.set_limit(seconds)

    def _recent_menu(self) -> Gtk.Menu:
        """The last RECENT sessions, newest first (not the one being recorded)."""
        sub = Gtk.Menu()
        current = self.rec.dir if self.rec else None
        dirs = [d for d in session.list_sessions(self.cfg.recordings_dir) if d != current][-RECENT:][::-1]
        if not dirs:
            sub.append(self._item("No recordings yet", lambda *_: None, sensitive=False))
        for d in dirs:
            readable = d / session.READABLE_TRANSCRIPT
            actions = Gtk.Menu()
            actions.append(self._item("Open transcript", lambda *_, p=readable: _xdg_open(p),
                                      sensitive=readable.is_file()))
            actions.append(self._item("Open folder", lambda *_, p=d: _xdg_open(p)))
            item = Gtk.MenuItem(label=session.describe(d, self.cfg.transcription_enabled))
            item.set_submenu(actions)
            sub.append(item)
        return sub

    def _rebuild_later(self) -> None:
        """Rebuild after the current signal handler returns (the menu emitting it is replaced)."""
        def once() -> bool:
            self.rebuild()
            return False

        GLib.idle_add(once)

    def _item(self, label: str, fn: Callable, sensitive: bool = True) -> Gtk.MenuItem:
        item = Gtk.MenuItem(label=label)
        item.connect("activate", fn)
        item.set_sensitive(sensitive)
        return item

    def _check(self, label: str, active: bool, key: str, locked: bool) -> Gtk.CheckMenuItem:
        item = Gtk.CheckMenuItem(label=label)
        item.set_active(active)
        item.set_sensitive(not locked)  # sources can't change mid-recording
        item.connect("toggled", lambda w: self.save_config({key: w.get_active()}))
        return item

    # --- periodic --------------------------------------------------------------

    def _status_text(self) -> str:
        if self.rec:
            text = f"Recording {duration.clock(self.rec.elapsed())}"
            if self.rec.echo_decision:
                text += f" · {self.rec.echo_decision.label}"
            if self.worker_status:
                text += f" · {self.worker_status}"
            return text
        return self.worker_status or "Idle"

    def tick(self) -> bool:
        self.status_item.set_label(self._status_text())
        if not self.rec:
            self.ind.set_label("", "")
            return True
        if problem := self.rec.problem():
            log.error("%s", problem)
            notify("trailmix: recording stopped", problem.splitlines()[0])
            self.stop()
            return True
        check = recording.check_limit(self.limit, self.rec.elapsed())
        self.limit = check.limit
        if check.action is recording.LimitAction.STOP:
            notify("trailmix", "time limit reached, recording stopped")
            self.stop()
            return True
        if check.action is recording.LimitAction.WARN:
            notify("trailmix", "recording stops in 5 minutes (Stop after › Add… to extend)")
        if self._check_silence():
            return True
        self.ind.set_label(check.label, "0:00:00")
        return True

    def _check_silence(self) -> bool:
        """Apply the stop on silence; True if it stopped the recording."""
        assert self.rec is not None
        window = self.cfg.stop_after_silence_minutes * 60
        if (sound := self.rec.sound_seconds(window)) is None:
            return False
        c = silence.check(self.silence, time.monotonic(), *sound, window)
        self.silence = c.state
        if c.action is silence.SilenceAction.NONE:
            return False
        text = silence.message(c.action, window)
        log.info("%s", text)
        notify("trailmix", text)
        if c.action is silence.SilenceAction.STOP:
            self.stop()
            return True
        return False

    def _status_from_thread(self, text: str) -> None:
        def apply() -> bool:
            self.worker_status = text
            if not text:
                self.model_cached = self._check_model()
                self.rebuild()
            else:
                self.status_item.set_label(self._status_text())
            return False

        GLib.idle_add(apply)

    # --- actions ---------------------------------------------------------------

    def start(self, *_: object) -> None:
        try:
            self.limit = recording.limit_for(self.cfg, self.next_limit_s)
            self.silence = silence.SilenceState()
            self.rec = recording.start(self.cfg)
        except portal.PortalCancelled:
            self.rec = None  # user closed the picker: not an error
        except Exception as e:  # noqa: BLE001 - GTK handler: report, keep the tray alive
            log.exception("could not start recording")
            notify("trailmix: can't record", str(e))
            self.rec = None
        self.rebuild()

    def toggle(self, *_: object) -> bool:
        """SIGUSR1, from `trailmix toggle` (a keyboard shortcut): start or stop."""
        if self.rec:
            self.stop()
        else:
            self.start()
        return True  # keep the signal handler

    def stop(self, *_: object) -> None:
        rec, self.rec = self.rec, None
        self.next_limit_s = None  # a limit applies to one recording
        if rec:
            rec.stop()
            self.worker.submit(rec.dir)
        self.rebuild()

    def set_limit(self, seconds: float | None) -> None:
        if self.rec:
            self.limit = dataclasses.replace(self.limit, user_s=seconds, warned=False)
        else:
            self.next_limit_s = seconds
        self._rebuild_later()

    def extend(self, seconds: float) -> None:
        if self.rec:
            self.limit = self.limit.extended(seconds, self.rec.elapsed())
            self.rebuild()

    def custom_limit(self, *_: object) -> None:
        dialog = Gtk.Dialog(title="trailmix: stop after", flags=0)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Set", Gtk.ResponseType.OK)
        entry = Gtk.Entry(placeholder_text="70, 70m, 1:10 or 1h10m", activates_default=True)
        dialog.set_default_response(Gtk.ResponseType.OK)
        hint = Gtk.Label(label="Total recording length. A bare number means minutes.")
        box = dialog.get_content_area()
        box.set_spacing(8)
        box.set_border_width(12)
        box.add(hint)
        box.add(entry)
        dialog.show_all()
        while dialog.run() == Gtk.ResponseType.OK:
            try:
                secs = duration.parse_duration(entry.get_text())
            except ValueError as e:
                hint.set_text(str(e))
                continue
            if self.rec and secs <= self.rec.elapsed():
                hint.set_text("that is shorter than what's already recorded")
                continue
            self.set_limit(secs)
            break
        dialog.destroy()

    def open_folder(self, *_: object) -> None:
        self.cfg.recordings_dir.mkdir(parents=True, exist_ok=True)
        subprocess.Popen(["xdg-open", str(self.cfg.recordings_dir)])

    def change_folder(self, *_: object) -> None:
        dialog = Gtk.FileChooserDialog(title="Recordings folder", action=Gtk.FileChooserAction.SELECT_FOLDER)
        dialog.add_buttons("Cancel", Gtk.ResponseType.CANCEL, "Select", Gtk.ResponseType.OK)
        if self.cfg.recordings_dir.exists():
            dialog.set_current_folder(str(self.cfg.recordings_dir))
        if dialog.run() == Gtk.ResponseType.OK:
            self.save_config({"recordings_dir": str(Path(dialog.get_filename()))})
        dialog.destroy()

    def download_model(self, *_: object) -> None:
        def run() -> None:
            self._status_from_thread("Downloading model…")
            try:
                self.worker.engine()  # downloads, then checks that it loads
                self.worker.release()
            except Exception as e:  # noqa: BLE001 - thread: report instead of dying silently
                log.exception("model download failed")
                notify("trailmix: model download failed", str(e))
            self._status_from_thread("")

        threading.Thread(target=run, daemon=True).start()

    def save_config(self, updates: dict) -> None:
        try:
            self.cfg = config.save(config.patched(self.cfg.raw, updates))
        except Exception as e:  # noqa: BLE001 - GTK handler: report, keep the tray alive
            log.exception("could not save config")
            notify("trailmix: config not saved", str(e))
        self._rebuild_later()

    def quit(self, *_: object) -> bool:
        if self.rec:
            self.rec.stop()  # finalized on disk; mixed + transcribed on next launch
            self.rec = None
        Gtk.main_quit()
        return False

    def _check_model(self) -> bool:
        try:
            return engine.is_cached(self.cfg.model, self.cfg.quantization)
        except Exception as e:  # noqa: BLE001 - menu state only; logged, shown as "not downloaded"
            log.warning("could not check the model cache: %s", e)
            return False


def _xdg_open(path: Path) -> None:
    subprocess.Popen(["xdg-open", str(path)])


def main(cfg: config.Config) -> int:
    lock = recording.acquire_lock()
    try:
        if ids := echo.remove_stale():
            log.warning("removed echo canceller left by a crashed run: module %s", ", ".join(ids))
    except Exception as e:  # noqa: BLE001 - best-effort cleanup, must not block startup
        log.warning("could not check for a stale echo canceller: %s", e)
    Tray(cfg)
    log.info("trailmix tray started; recordings in %s", cfg.recordings_dir)
    Gtk.main()
    lock.close()
    return 0

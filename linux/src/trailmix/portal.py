"""xdg-desktop-portal ScreenCast: ask the desktop for a monitor or window stream.

The desktop shows its own picker; trailmix never sees the window list. With
persist_mode=2 the portal returns a restore token, and passing it back next
time restores the same source without the picker (until the token stops
matching, e.g. the window's app was restarted). The portal spec calls the
token single-use, so the one returned by every Start is saved and the next
Start uses that. (xdg-desktop-portal 1.22 with GNOME 50 returned the same
token each time and accepted an already-used one again; nothing here relies
on that.)

Every portal call answers through a Request object's Response signal, so each
step runs a short nested GLib main loop until that signal arrives.
"""

import functools
import json
import os
import secrets
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import gi

gi.require_version("Gio", "2.0")
from gi.repository import Gio, GLib  # noqa: E402

from trailmix import paths  # noqa: E402

BUS_NAME = "org.freedesktop.portal.Desktop"
OBJECT_PATH = "/org/freedesktop/portal/desktop"
SCREENCAST = "org.freedesktop.portal.ScreenCast"

SOURCE_MONITOR, SOURCE_WINDOW = 1, 2
CURSOR_EMBEDDED = 2
PERSIST_UNTIL_REVOKED = 2
PICKER_TIMEOUT_S = 300
SOURCE_NAMES = {SOURCE_MONITOR: "screen", SOURCE_WINDOW: "window"}


class PortalError(RuntimeError):
    pass


class PortalCancelled(PortalError):
    pass


@dataclass(frozen=True)
class Remembered:
    token: str
    source_type: int

    @property
    def label(self) -> str:
        return SOURCE_NAMES.get(self.source_type, "screen or window")


@dataclass(frozen=True)
class Stream:
    session_handle: str
    fd: int
    node_id: int
    source_type: int
    restore_token: str | None


def request_path(unique_name: str, token: str) -> str:
    """Where the portal will publish the Request for `token` (portal spec)."""
    sender = unique_name.lstrip(":").replace(".", "_")
    return f"{OBJECT_PATH}/request/{sender}/{token}"


def _token() -> str:
    return f"trailmix_{secrets.token_hex(6)}"


# --- remembered selection (state, not config) -----------------------------------


def _state_file() -> Path:
    return paths.state_dir() / "screencast.json"


def load_remembered() -> Remembered | None:
    try:
        d = json.loads(_state_file().read_text())
        return Remembered(str(d["token"]), int(d["source_type"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None


def save_remembered(r: Remembered | None) -> None:
    f = _state_file()
    if r is None:
        f.unlink(missing_ok=True)
        return
    f.parent.mkdir(parents=True, exist_ok=True)
    tmp = f.with_suffix(".tmp")
    tmp.write_text(json.dumps({"token": r.token, "source_type": r.source_type}))
    os.replace(tmp, f)


# --- D-Bus ----------------------------------------------------------------------


@functools.cache
def _bus() -> Gio.DBusConnection:
    """The session bus, kept alive for the life of the process.

    Gio only holds its shared connection weakly: once Python dropped the last
    reference the connection closed, and the portal closes every ScreenCast
    session whose owner disconnects, so the stream vanished milliseconds after
    Start. Caching it here is the reference that keeps sessions alive.
    """
    return Gio.bus_get_sync(Gio.BusType.SESSION, None)


def _request(bus: Gio.DBusConnection, method: str, args: GLib.Variant, token: str,
             timeout_s: int = 30) -> dict[str, Any]:
    """Call a portal method and wait for its Request::Response."""
    path = request_path(bus.get_unique_name(), token)
    loop = GLib.MainLoop()
    outcome: dict[str, Any] = {}

    def on_response(_c, _s, _p, _i, _sig, params: GLib.Variant) -> None:
        outcome["code"], outcome["results"] = params.unpack()
        loop.quit()

    def on_timeout() -> bool:
        outcome.setdefault("code", -1)
        loop.quit()
        return False

    # Subscribe before calling: the response can arrive before call_sync returns.
    sub = bus.signal_subscribe(BUS_NAME, "org.freedesktop.portal.Request", "Response", path,
                               None, Gio.DBusSignalFlags.NONE, on_response)
    timer = 0
    try:
        bus.call_sync(BUS_NAME, OBJECT_PATH, SCREENCAST, method, args, None,
                      Gio.DBusCallFlags.NONE, -1, None)
        if "code" not in outcome:
            timer = GLib.timeout_add_seconds(timeout_s, on_timeout)
            loop.run()
    finally:
        bus.signal_unsubscribe(sub)
        if timer and outcome.get("code") != -1:
            GLib.source_remove(timer)
    code = outcome.get("code")
    if code == 0:
        return outcome["results"]
    if code == 1:
        raise PortalCancelled(f"{method}: cancelled in the picker")
    if code == -1:
        raise PortalError(f"{method}: no answer from the portal within {timeout_s} s")
    raise PortalError(f"{method}: portal error (response {code})")


def version() -> int:
    v = _bus().call_sync(BUS_NAME, OBJECT_PATH, "org.freedesktop.DBus.Properties", "Get",
                         GLib.Variant("(ss)", (SCREENCAST, "version")), None,
                         Gio.DBusCallFlags.NONE, 5000, None)
    return int(v.unpack()[0])


def start(remembered: Remembered | None) -> Stream:
    """Open a ScreenCast session (showing the picker unless `remembered` restores)."""
    bus = _bus()
    t = _token()
    res = _request(bus, "CreateSession", GLib.Variant("(a{sv})", ({
        "handle_token": GLib.Variant("s", t),
        "session_handle_token": GLib.Variant("s", _token()),
    },)), t)
    session_handle = res["session_handle"]
    try:
        t = _token()
        opts = {
            "handle_token": GLib.Variant("s", t),
            "types": GLib.Variant("u", SOURCE_MONITOR | SOURCE_WINDOW),
            "multiple": GLib.Variant("b", False),
            "cursor_mode": GLib.Variant("u", CURSOR_EMBEDDED),
            "persist_mode": GLib.Variant("u", PERSIST_UNTIL_REVOKED),
        }
        if remembered:
            opts["restore_token"] = GLib.Variant("s", remembered.token)
        _request(bus, "SelectSources", GLib.Variant("(oa{sv})", (session_handle, opts)), t)
        t = _token()
        res = _request(bus, "Start", GLib.Variant("(osa{sv})", (session_handle, "", {
            "handle_token": GLib.Variant("s", t)})), t, timeout_s=PICKER_TIMEOUT_S)
        streams = res.get("streams") or []
        if not streams:
            raise PortalError("Start: the portal returned no stream")
        node_id, props = streams[0]
        fd = _open_pipewire_remote(bus, session_handle)
    except Exception:
        close(session_handle)
        raise
    return Stream(session_handle, fd, int(node_id), int(props.get("source_type", 0)),
                  res.get("restore_token"))


def _open_pipewire_remote(bus: Gio.DBusConnection, session_handle: str) -> int:
    reply, fds = bus.call_with_unix_fd_list_sync(
        BUS_NAME, OBJECT_PATH, SCREENCAST, "OpenPipeWireRemote",
        GLib.Variant("(oa{sv})", (session_handle, {})), GLib.VariantType("(h)"),
        Gio.DBusCallFlags.NONE, -1, None, None)
    return fds.get(reply.unpack()[0])


def close(session_handle: str) -> None:
    try:
        _bus().call_sync(BUS_NAME, session_handle, "org.freedesktop.portal.Session", "Close",
                         None, None, Gio.DBusCallFlags.NONE, 5000, None)
    except GLib.Error:
        pass  # already closed by the desktop (e.g. user hit "Stop sharing")


def choose() -> Remembered:
    """Show the picker now, remember the choice, and close the session again."""
    s = start(None)
    os.close(s.fd)
    close(s.session_handle)
    if not s.restore_token:
        raise PortalError("the portal did not return a restore token (persist not supported?)")
    r = Remembered(s.restore_token, s.source_type)
    save_remembered(r)
    return r

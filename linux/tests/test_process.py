"""Process lifetime: the recorder's child must stop when trailmix is killed;
the lock file must keep the running trailmix's PID."""

import os
import signal
import subprocess
import sys
import time

import pytest

from trailmix import paths, recording

PARENT = """
import subprocess, sys
from trailmix import capture
child = subprocess.Popen(["sleep", "60"], preexec_fn=capture._die_with_parent(capture._libc_prctl()))
print(child.pid, flush=True)
sys.stdin.read()
"""


def _alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    with open(f"/proc/{pid}/stat") as f:  # a zombie waiting for its reaper is dead too
        return f.read().split(")")[-1].split()[0] != "Z"


def test_child_gets_sigint_when_parent_is_killed():
    parent = subprocess.Popen([sys.executable, "-c", PARENT], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
    child = int(parent.stdout.readline())
    assert _alive(child)
    parent.send_signal(signal.SIGKILL)
    parent.wait()
    deadline = time.monotonic() + 5
    while _alive(child) and time.monotonic() < deadline:
        time.sleep(0.05)
    try:
        assert not _alive(child)
    finally:
        if _alive(child):
            os.kill(child, signal.SIGKILL)


def test_failed_lock_keeps_the_holders_pid(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    held = recording.acquire_lock()
    with pytest.raises(SystemExit):
        recording.acquire_lock()  # a second trailmix, refused
    assert paths.lock_file().read_text() == str(os.getpid())
    held.close()


def test_lock_holder(tmp_path, monkeypatch):
    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    assert recording.lock_holder() is None  # no lock file
    held = recording.acquire_lock()
    assert recording.lock_holder() == os.getpid()
    held.close()
    assert recording.lock_holder() is None  # file left behind, lock released


def test_lock_holder_without_pid(tmp_path, monkeypatch):
    import fcntl

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    paths.state_dir().mkdir(parents=True)
    with paths.lock_file().open("w") as f:  # held, empty: what the old acquire_lock left
        fcntl.flock(f, fcntl.LOCK_EX)
        with pytest.raises(ValueError, match="PID is unknown"):
            recording.lock_holder()


def test_toggle_signals_the_running_trailmix(tmp_path, monkeypatch):
    from trailmix import cli

    monkeypatch.setenv("XDG_STATE_HOME", str(tmp_path))
    sent, notes = [], []
    monkeypatch.setattr(os, "kill", lambda pid, sig: sent.append((pid, sig)))
    monkeypatch.setattr(cli, "notify", lambda title, body: notes.append(body))
    assert cli.main(["toggle"]) == 1 and sent == [] and "not running" in notes[0]
    held = recording.acquire_lock()
    assert cli.main(["toggle"]) == 0
    assert sent == [(os.getpid(), signal.SIGUSR1)]
    held.close()

"""Desktop notifications via notify-send; clicking "Open folder" opens the session."""

import shutil
import subprocess
import threading
from pathlib import Path

from trailmix.log import log

OPEN_ACTION = "open"


def command(title: str, body: str, with_action: bool) -> list[str]:
    """notify-send arguments. A notification with a button is transient:
    notify-send waits for a click until the notification closes, and on
    GNOME a resident one stays in the list until dismissed, so the process
    lingered indefinitely. Transient ones close when the banner goes away."""
    cmd = ["notify-send", "--app-name=trailmix", "--icon=audio-input-microphone"]
    if with_action:
        cmd += ["--transient", f"--action={OPEN_ACTION}=Open folder"]
    return cmd + [title, body]


def notify(title: str, body: str, open_dir: Path | None = None) -> None:
    if not shutil.which("notify-send"):
        log.info("notification: %s: %s", title, body)
        return
    if open_dir is None:
        subprocess.Popen(command(title, body, with_action=False))
        return

    # Waits for the click (or the banner to close), so in a thread.
    def wait() -> None:
        out = subprocess.run(command(title, body, with_action=True), capture_output=True, text=True, check=False).stdout
        if out.strip() == OPEN_ACTION:
            subprocess.Popen(["xdg-open", str(open_dir)])

    threading.Thread(target=wait, daemon=True).start()

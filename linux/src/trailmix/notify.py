"""Desktop notifications via notify-send; clicking "Open folder" opens the session."""

import shutil
import subprocess
import threading
from pathlib import Path

from trailmix.log import log


def notify(title: str, body: str, open_dir: Path | None = None) -> None:
    if not shutil.which("notify-send"):
        log.info("notification: %s: %s", title, body)
        return
    cmd = ["notify-send", "--app-name=trailmix", "--icon=audio-input-microphone", title, body]
    if open_dir is None:
        subprocess.Popen(cmd)
        return
    # --action blocks until the notification is dismissed, so wait in a thread.
    def wait() -> None:
        out = subprocess.run(cmd + ["--action=open=Open folder"], capture_output=True, text=True).stdout
        if out.strip() == "open":
            subprocess.Popen(["xdg-open", str(open_dir)])

    threading.Thread(target=wait, daemon=True).start()

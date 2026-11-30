"""Logging to ~/.local/state/trailmix/trailmix.log and stderr."""

import logging
from datetime import datetime
from pathlib import Path

from trailmix import paths

log = logging.getLogger("trailmix")


def setup(verbose: bool = False) -> None:
    if log.handlers:
        return
    paths.state_dir().mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", "%Y-%m-%d %H:%M:%S")
    for handler in (logging.FileHandler(paths.log_file()), logging.StreamHandler()):
        handler.setFormatter(fmt)
        log.addHandler(handler)
    log.setLevel(logging.DEBUG if verbose else logging.INFO)


def session_log(session_dir: Path, message: str) -> None:
    """Append to the session's transcript.log and mirror to the main log."""
    stamp = datetime.now().isoformat(timespec="seconds")
    with (session_dir / "transcript.log").open("a") as f:
        f.write(f"{stamp} {message}\n")
    log.info("%s: %s", session_dir.name, message)

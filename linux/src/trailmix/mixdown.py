"""Build mixed.m4a: every track, aligned by start offset, in one AAC file.

Written to mix.tmp.m4a, verified by ffprobe, then renamed: the final name
is the completion marker.
"""

import json
import os
import subprocess
from collections.abc import Sequence
from pathlib import Path

from trailmix import session


def mix_command(inputs: Sequence[tuple[Path, int]], out: Path) -> list[str]:
    """inputs: (path, offset_ms). Mono tracks are upmixed to stereo before mixing."""
    if not inputs:
        raise ValueError("no tracks to mix")
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    for path, _ in inputs:
        cmd += ["-i", str(path)]
    chains = [
        f"[{i}:a]adelay={max(0, off)}:all=1,aformat=sample_rates=48000:channel_layouts=stereo[a{i}]"
        for i, (_, off) in enumerate(inputs)
    ]
    labels = "".join(f"[a{i}]" for i in range(len(inputs)))
    if len(inputs) == 1:
        graph = chains[0].replace("[a0]", "[out]")
    else:
        graph = ";".join(chains) + (
            f";{labels}amix=inputs={len(inputs)}:duration=longest:normalize=0,"
            "alimiter=limit=0.97:level=0[out]"
        )
    return cmd + [
        "-filter_complex", graph, "-map", "[out]",
        "-c:a", "aac", "-b:a", "160k", "-movflags", "+faststart", str(out),
    ]


# --- I/O ---------------------------------------------------------------------


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    return float(json.loads(out)["format"]["duration"])


def mix_session(session_dir: Path, meta: session.Meta) -> Path:
    inputs = [
        (session_dir / f, meta.start_offset_ms.get(t, 0))
        for t, f in meta.files.items()
        if (session_dir / f).is_file()
    ]
    tmp = session_dir / session.MIX_TEMP
    final = session_dir / session.MIXED_AUDIO
    proc = subprocess.run(mix_command(inputs, tmp), capture_output=True, text=True)
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg mix failed: {proc.stderr.strip()[-500:]}")
    if probe_duration(tmp) <= 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("mix came out empty")
    os.replace(tmp, final)
    return final

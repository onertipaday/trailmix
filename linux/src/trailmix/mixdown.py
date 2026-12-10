"""Build mixed.m4a (every audio track, aligned by start offset, in one AAC
file) and mixed.mp4 (video.mkv + mixed.m4a, streams copied, not re-encoded).

Each is written to a temp name, verified by ffprobe, then renamed: the final
name is the completion marker.
"""

import json
import os
import re
import subprocess
from collections.abc import Sequence
from pathlib import Path

from trailmix import session

MIX_BITRATE = "96k"  # AAC stereo, speech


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
        "-c:a", "aac", "-b:a", MIX_BITRATE, "-movflags", "+faststart", str(out),
    ]


def remux_command(video: Path, video_offset_ms: int, codec: str, audio: Path | None, out: Path) -> list[str]:
    """Copy video (shifted to its place on the session clock) and the mixed audio into MP4.

    mixed.m4a already starts at session time 0, so only the video moves.
    HEVC gets the `hvc1` tag, which QuickTime and Apple players require.
    """
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-y"]
    if video_offset_ms > 0:
        cmd += ["-itsoffset", f"{video_offset_ms / 1000:.3f}"]
    cmd += ["-i", str(video)]
    if audio is not None:
        cmd += ["-i", str(audio)]
    cmd += ["-map", "0:v:0"] + (["-map", "1:a:0"] if audio is not None else [])
    cmd += ["-c", "copy"] + (["-tag:v", "hvc1"] if codec == "hevc" else [])
    return cmd + ["-movflags", "+faststart", str(out)]


def same_video(src_packets: int, out_packets: int) -> bool:
    """True when mixed.mp4 holds every video packet of video.mkv (a stream
    copy), so video.mkv is redundant."""
    return src_packets > 0 and src_packets == out_packets


# --- I/O ---------------------------------------------------------------------


def probe_duration(path: Path) -> float:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    duration = json.loads(out).get("format", {}).get("duration")
    if duration is not None:
        return float(duration)
    # A Matroska file cut off by a crash has no duration header: read it to the
    # end with stream copy (no decoding) and take the last timestamp.
    log = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-i", str(path), "-map", "0", "-c", "copy", "-f", "null", "-"],
        capture_output=True, text=True, check=False,  # only the progress log is needed
    ).stderr
    times = re.findall(r"time=(\d+):(\d+):([\d.]+)", log)
    if not times:
        raise RuntimeError(f"{path.name}: can't determine duration")
    h, m, sec = times[-1]
    return int(h) * 3600 + int(m) * 60 + float(sec)


def mix_session(session_dir: Path, meta: session.Meta) -> Path:
    inputs = [
        (session_dir / f, meta.start_offset_ms.get(t, 0))
        for t, f in session.audio_files(meta).items()
        if (session_dir / f).is_file()
    ]
    tmp = session_dir / session.MIX_TEMP
    final = session_dir / session.MIXED_AUDIO
    proc = subprocess.run(mix_command(inputs, tmp), capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg mix failed: {proc.stderr.strip()[-500:]}")
    if probe_duration(tmp) <= 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("mix came out empty")
    os.replace(tmp, final)
    return final


def video_codec(path: Path) -> str:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries", "stream=codec_name",
         "-of", "json", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout
    streams = json.loads(out).get("streams") or []
    if not streams:
        raise RuntimeError(f"{path.name}: no video stream")
    return str(streams[0]["codec_name"])


def video_packets(path: Path) -> int:
    """Number of packets in the first video stream (demuxed, not decoded)."""
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-select_streams", "v:0", "-count_packets",
         "-show_entries", "stream=nb_read_packets", "-of", "csv=p=0", str(path)],
        check=True, capture_output=True, text=True,
    ).stdout.strip()
    return int(out) if out.isdigit() else 0


def remux_video(session_dir: Path, meta: session.Meta) -> Path:
    video = session_dir / session.VIDEO
    audio = session_dir / session.MIXED_AUDIO
    tmp = session_dir / session.VIDEO_TEMP
    final = session_dir / session.MIXED_VIDEO
    cmd = remux_command(video, meta.start_offset_ms.get("video", 0), video_codec(video),
                        audio if audio.is_file() else None, tmp)
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(f"ffmpeg remux failed: {proc.stderr.strip()[-500:]}")
    if probe_duration(tmp) <= 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("remux came out empty")
    os.replace(tmp, final)
    return final

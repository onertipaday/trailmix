"""Real ffmpeg, synthetic audio: the mix must place each track at its offset."""

import shutil
import subprocess
from datetime import datetime, timezone

import numpy as np
import pytest

from trailmix import engine, jobs, mixdown, session

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")


def _tone(path, freq, seconds, channels):
    subprocess.run(
        ["ffmpeg", "-loglevel", "error", "-y", "-f", "lavfi", "-i",
         f"sine=frequency={freq}:duration={seconds}:sample_rate=48000",
         "-ac", str(channels), "-c:a", "libopus", "-b:a", "64k", str(path)],
        check=True,
    )


def _onset(wave, sr=engine.SAMPLE_RATE, thresh=0.05):
    return int(np.argmax(np.abs(wave) > thresh)) / sr


def test_mix_aligns_tracks_by_offset(tmp_path):
    _tone(tmp_path / "mic.ogg", 440, 1.0, 1)
    _tone(tmp_path / "system.ogg", 880, 1.0, 2)
    t = datetime(2026, 1, 1, tzinfo=timezone.utc)
    meta = session.Meta(t, t, dict(session.TRACK_FILES), {"mic": 0, "system": 1500},
                        {"microphone": True, "computer_audio": True})
    out = mixdown.mix_session(tmp_path, meta)
    assert out.name == "mixed.m4a" and not (tmp_path / session.MIX_TEMP).exists()
    assert 2.4 < mixdown.probe_duration(out) < 2.7  # 1.5 s offset + 1 s tone
    wave = engine.decode(out)
    sr = engine.SAMPLE_RATE
    assert _onset(wave) < 0.1
    gap = wave[int(1.15 * sr):int(1.45 * sr)]  # between the mic tone and the delayed system tone
    assert np.abs(gap).max() < 0.02
    assert np.abs(wave[int(1.7 * sr):int(2.3 * sr)]).max() > 0.05  # lavfi sine peaks at 1/8 full scale


def test_finish_recovers_crashed_session_without_transcription(tmp_path):
    from trailmix import config

    d = tmp_path / "2026.11.30-1415"
    d.mkdir()
    _tone(d / "mic.ogg", 440, 1.0, 1)
    (d / session.CAPTURE_LOG).write_text(
        "Input #0, pulse, from 'x':\n  Duration: N/A, start: 100.000000, bitrate: 1 kb/s\n")
    cfg = config.from_dict({"recordings_dir": str(tmp_path), "transcription": {"enabled": False}})
    assert jobs.pending(cfg) == [d]
    jobs.finish(d, cfg, get_engine=lambda: pytest.fail("must not load a model"), status=lambda s: None)
    meta = session.read_meta(d)
    assert meta.recovered and meta.files == {"mic": "mic.ogg"} and meta.start_offset_ms == {"mic": 0}
    assert (d / session.MIXED_AUDIO).exists()
    assert jobs.pending(cfg) == []

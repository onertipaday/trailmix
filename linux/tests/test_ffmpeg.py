"""Real ffmpeg, synthetic audio: the mix must place each track at its offset."""

import shutil
import subprocess
from datetime import UTC, datetime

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
    t = datetime(2026, 1, 1, tzinfo=UTC)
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


def test_transcribe_writes_readable_subtitles_then_json(tmp_path):
    _tone(tmp_path / "mic.ogg", 440, 1.0, 1)
    t = datetime(2026, 1, 1, tzinfo=UTC)
    meta = session.Meta(t, t, {"mic": "mic.ogg"}, {"mic": 250}, {"microphone": True})
    n = jobs.transcribe(tmp_path, meta, lambda wave: [(0.0, 0.5, "Ciao"), (0.6, 0.8, "Okay.")], "m", True)
    assert n == 1  # the filler-only segment is dropped
    srt = (tmp_path / session.SUBTITLES).read_text()
    assert "00:00:00,250 --> 00:00:00,750\nMic: Ciao" in srt
    cues = subprocess.run(["ffprobe", "-v", "error", "-count_packets", "-show_entries", "stream=nb_read_packets",
                           "-of", "csv=p=0", str(tmp_path / session.SUBTITLES)],
                          capture_output=True, text=True, check=True).stdout.strip()
    assert cues == "1"  # ffmpeg reads it as SubRip
    assert (tmp_path / session.READABLE_TRANSCRIPT).exists() and (tmp_path / session.TRANSCRIPT).exists()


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


def test_worker_releases_the_model_when_the_queue_is_empty(tmp_path, monkeypatch):
    import threading

    from trailmix import config

    loads, done = [], threading.Event()
    monkeypatch.setattr(jobs.engine, "load", lambda spec: loads.append(spec) or (lambda wave: []))
    monkeypatch.setattr(jobs, "finish", lambda d, cfg, get_engine, status: get_engine())
    cfg = config.from_dict({"recordings_dir": str(tmp_path)})
    worker = jobs.Worker(lambda: cfg, lambda text: done.set() if text == "" else None)
    for expected in (1, 2):  # released after the first, so loaded again for the second
        done.clear()
        worker.submit(tmp_path)
        assert done.wait(5)
        assert len(loads) == expected


def test_drop_raw_video_keeps_the_file_when_it_cannot_count(tmp_path, monkeypatch):
    (tmp_path / session.VIDEO).write_bytes(b"x")
    (tmp_path / session.MIXED_VIDEO).write_bytes(b"x")

    def broken(path):
        raise subprocess.CalledProcessError(1, ["ffprobe"], stderr="boom")

    monkeypatch.setattr(mixdown, "video_packets", broken)
    jobs.drop_raw_video(tmp_path)  # an optimization: must not abort finish() before transcription
    assert (tmp_path / session.VIDEO).exists()
    assert "kept video.mkv" in (tmp_path / session.TRANSCRIPT_LOG).read_text()

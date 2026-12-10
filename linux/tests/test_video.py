"""Real GStreamer + ffmpeg with a test video source (no portal, no screen)."""

import shutil
import subprocess
import time
from datetime import UTC, datetime, timedelta

import pytest

video = pytest.importorskip("trailmix.video")
from trailmix import capture, config, jobs, mixdown, session

pytestmark = pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")

TEST_SOURCE = "videotestsrc is-live=true pattern=ball name=src ! video/x-raw,width=640,height=360,framerate=30/1"


def _probe(path, entries, *extra):
    return subprocess.run(["ffprobe", "-v", "error", *extra, "-show_entries", entries, "-of", "csv=p=0", str(path)],
                          capture_output=True, text=True, check=True).stdout.split()


def test_encoder_candidates_prefer_requested_codec():
    names = [e.element for e in video.candidates("hevc")]
    assert names[:2] == ["vah265enc", "nvh265enc"] and names[-1] == "x264enc"
    with pytest.raises(ValueError):
        video.candidates("av1")


def test_pipeline_description_names_source_and_rate(tmp_path):
    enc = video.Encoder("x264enc", "h264")
    desc = video.pipeline_description(video.portal_source(7, 42), enc, 30, tmp_path / "v.mkv")
    assert "pipewiresrc fd=7 path=42" in desc and "name=src" in desc
    assert "framerate=30/1" in desc and "h264parse ! matroskamux" in desc


def test_record_stop_then_remux_with_audio(tmp_path):
    rec = video.VideoRecorder(TEST_SOURCE, "hevc", 30, tmp_path)
    time.sleep(2)
    assert rec.error() is None
    assert rec.stop()
    first = session.first_frame_wallclock((tmp_path / session.VIDEO_LOG).read_text())
    assert first is not None and abs(first - rec.first_frame) < 1e-3
    frames = int(_probe(tmp_path / session.VIDEO, "stream=nb_read_frames", "-count_frames")[0])
    assert 50 <= frames <= 70  # ~2 s at 30 fps

    subprocess.run(["ffmpeg", "-loglevel", "error", "-f", "lavfi", "-i", "sine=f=440:d=3",
                    "-c:a", "aac", str(tmp_path / session.MIXED_AUDIO)], check=True)
    t = datetime(2026, 1, 1, tzinfo=UTC)
    meta = session.Meta(t, t + timedelta(seconds=3), {"video": session.VIDEO}, {"video": 500}, {})
    out = mixdown.remux_video(tmp_path, meta)
    streams = _probe(out, "stream=codec_type,codec_tag_string,start_time")
    vcodec = mixdown.video_codec(tmp_path / session.VIDEO)
    expected_tag = {"hevc": "hvc1", "h264": "avc1"}[vcodec]
    assert any(s.startswith("video,") and expected_tag in s for s in streams), streams
    assert any(s.startswith("audio,") for s in streams)
    vstart = float(next(s for s in streams if s.startswith("video,")).split(",")[-1])
    assert 0.45 < vstart < 0.55  # shifted by its 500 ms offset


def test_crash_truncated_mkv_is_readable(tmp_path):
    rec = video.VideoRecorder(TEST_SOURCE, "h264", 30, tmp_path)
    time.sleep(2)
    rec.release()  # no EOS: like a crash, the muxer never finalizes
    d = mixdown.probe_duration(tmp_path / session.VIDEO)
    assert 1.0 < d < 3.0
    starts = {"video": session.first_frame_wallclock((tmp_path / session.VIDEO_LOG).read_text())}
    assert capture.start_offsets_ms(["video"], starts) == {"video": 0}


@pytest.mark.parametrize("keep", [False, True])
def test_finish_drops_raw_video_once_remuxed(tmp_path, keep):
    d = tmp_path / "2026.11.30-1415"
    d.mkdir()
    rec = video.VideoRecorder(TEST_SOURCE, "h264", 30, d)
    time.sleep(1)
    assert rec.stop()
    packets = mixdown.video_packets(d / session.VIDEO)
    t = datetime(2026, 1, 1, tzinfo=UTC)
    meta = session.Meta(t, t + timedelta(seconds=1), {"video": session.VIDEO}, {"video": 0}, {"video": True})
    session.write_json_atomic(d / session.META, meta.to_dict())
    cfg = config.from_dict({"recordings_dir": str(tmp_path), "capture": {"keep_raw_video": keep}})
    jobs.finish(d, cfg, get_engine=lambda: pytest.fail("no audio: no model"), status=lambda s: None)
    assert mixdown.video_packets(d / session.MIXED_VIDEO) == packets > 0
    assert (d / session.VIDEO).exists() is keep
    assert jobs.pending(cfg) == []

import shutil
import time

import numpy as np
import pytest

from trailmix import config, silence
from trailmix.silence import ARM_AFTER_SOUND_S, GRACE_S, SilenceAction, SilenceState

W = 600.0  # 10-minute window


def _frame(rms_dbfs: float) -> bytes:
    n = int(silence.SAMPLE_RATE * silence.FRAME_S)
    amp = 10 ** (rms_dbfs / 20) * np.sqrt(2)  # sine peak for that RMS
    x = amp * np.sin(2 * np.pi * 440 * np.arange(n) / silence.SAMPLE_RATE)
    return (x * 32767).astype(np.int16).tobytes()


def test_frame_has_sound_threshold():
    assert silence.frame_has_sound(_frame(-40))
    assert not silence.frame_has_sound(_frame(-50))
    assert not silence.frame_has_sound(b"")


def test_not_armed_before_enough_sound():
    """A recording started early, waiting in a call's lobby, is not stopped."""
    c = silence.check(SilenceState(), 1000, 0, ARM_AFTER_SOUND_S - 1, W)
    assert c.action is SilenceAction.NONE and c.state.warned_at is None


def test_off_when_window_is_zero():
    assert silence.check(SilenceState(), 1000, 0, 3600, 0).action is SilenceAction.NONE


def test_warn_then_stop_after_grace():
    c = silence.check(SilenceState(), 1000, 2, 900, W)
    assert c.action is SilenceAction.WARN and c.state.warned_at == 1000
    assert silence.check(c.state, 1000 + GRACE_S - 1, 2, 900, W).action is SilenceAction.NONE
    assert silence.check(c.state, 1000 + GRACE_S, 2, 900, W).action is SilenceAction.STOP


def test_sound_after_warning_resumes_and_rearms():
    warned = silence.check(SilenceState(), 1000, 0, 900, W).state
    c = silence.check(warned, 1030, silence.MIN_SOUND_S, 910, W)
    assert c.action is SilenceAction.RESUMED and c.state.warned_at is None
    assert silence.check(c.state, 1031, silence.MIN_SOUND_S, 910, W).action is SilenceAction.NONE


def test_messages_read_well_for_any_window():
    assert silence.message(SilenceAction.WARN, 600).startswith("almost no sound for 10 minutes: recording stops in 2 minutes")
    assert silence.message(SilenceAction.STOP, 30) == "almost no sound for 2 minutes 30 seconds, recording stopped"
    assert silence.message(SilenceAction.NONE, 600) == ""


def test_monitor_command_sums_tracks():
    one = silence.monitor_command(["mic0"])
    assert "-filter_complex" not in one and one[-1] == "pipe:1"
    two = silence.monitor_command(["mic0", "sink0.monitor"])
    assert "[0:a][1:a]amix=inputs=2:normalize=0[a]" in two
    with pytest.raises(ValueError):
        silence.monitor_command([])


def test_config_silence_minutes():
    assert config.from_dict({}).stop_after_silence_minutes == 10
    assert config.from_dict({"stop_after_silence_minutes": 0}).stop_after_silence_minutes == 0
    with pytest.raises(config.ConfigError):
        config.from_dict({"stop_after_silence_minutes": -1})


@pytest.mark.skipif(not shutil.which("ffmpeg"), reason="needs ffmpeg")
def test_monitor_counts_sound_frames():
    """1 s of tone, then 1.5 s of silence, from ffmpeg's lavfi in place of PulseAudio."""
    src = "sine=f=440:sample_rate=8000:duration=1,volume=0.1[s];anullsrc=r=8000:cl=mono,atrim=0:1.5[z];[s][z]concat=v=0:a=1"
    cmd = ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-re", "-f", "lavfi", "-i", src,
           "-ac", "1", "-ar", "8000", "-f", "s16le", "pipe:1"]
    mon = silence.SoundMonitor(cmd)
    deadline = time.monotonic() + 10
    while mon.alive() and time.monotonic() < deadline:
        time.sleep(0.1)
    in_window, total = mon.sound_seconds(60, time.monotonic())
    mon.stop()
    assert 0.8 <= total <= 1.2
    assert in_window == total
    assert mon.sound_seconds(1.0, time.monotonic())[0] == 0  # the tone ended > 1.5 s ago

from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest

from trailmix import capture, config, duration, echo, mixdown, recording, session, transcript
from trailmix.cli import levels

# --- duration ------------------------------------------------------------------


@pytest.mark.parametrize(
    "text,seconds",
    [("70", 4200), ("70m", 4200), ("1:10", 4200), ("1h10m", 4200), ("90s", 90),
     ("1h", 3600), ("1:10:30", 4230), ("1h10m30s", 4230), (" 2H ", 7200)],
)
def test_parse_duration(text, seconds):
    assert duration.parse_duration(text) == seconds


@pytest.mark.parametrize("text", ["", "abc", "1:70", "h", "0", "-5", "1.5h"])
def test_parse_duration_rejects(text):
    with pytest.raises(ValueError):
        duration.parse_duration(text)


def test_parse_duration_cap():
    with pytest.raises(ValueError, match="8 hours"):
        duration.parse_duration("9h")
    assert duration.parse_duration("8h") == 8 * 3600


def test_describe_and_clock():
    assert duration.describe(4200) == "1 hour 10 minutes"
    assert duration.describe(61) == "1 minute 1 second"
    assert duration.clock(4200) == "1:10:00"
    assert duration.clock(75) == "1:15"


# --- config --------------------------------------------------------------------


def test_config_defaults():
    cfg = config.from_dict({})
    assert cfg.microphone and cfg.computer_audio and cfg.transcription_enabled
    assert cfg.echo_cancellation == "auto"
    assert cfg.max_recording_hours == 8
    assert cfg.model == "nemo-parakeet-tdt-0.6b-v3" and cfg.quantization is None  # fp32


def test_config_quantization_names():
    assert config.from_dict({"transcription": {"quantization": "fp32"}}).quantization is None
    assert config.from_dict({"transcription": {"quantization": None}}).quantization is None
    assert config.from_dict({"transcription": {"quantization": "int8"}}).quantization == "int8"


def test_config_reads_nested_and_expands_home():
    cfg = config.from_dict({"recordings_dir": "~/x", "sources": {"microphone": False},
                            "transcription": {"model": "nemo-parakeet-tdt-0.6b-v2"}})
    assert cfg.recordings_dir == Path.home() / "x"
    assert cfg.microphone is False
    assert cfg.model.endswith("v2")


def test_config_capture():
    assert config.from_dict({}).video is False
    cfg = config.from_dict({"capture": {"mode": "screen", "fps": 15, "codec": "h264"}})
    assert (cfg.video, cfg.fps, cfg.codec) == (True, 15, "h264")
    assert cfg.keep_raw_video is False
    assert config.from_dict({"capture": {"keep_raw_video": True}}).keep_raw_video is True


@pytest.mark.parametrize("bad", [{"capture": {"mode": "window"}}, {"capture": {"fps": 0}},
                                 {"capture": {"codec": "av1"}}, {"capture": {"fps": 30.5}},
                                 {"sources": {"microphone": "yes"}}, {"max_recording_hours": True},
                                 {"capture": {"keep_raw_video": "no"}},
                                 {"max_recording_hours": -1}, {"transcription": {"engine": "whisper"}}])
def test_config_rejects(bad):
    with pytest.raises(config.ConfigError):
        config.from_dict(bad)


def test_patched_preserves_unrelated_keys_and_does_not_mutate():
    raw = {"sources": {"microphone": True, "computer_audio": True}, "custom": 1}
    out = config.patched(raw, {"sources.microphone": False, "audio.mic_source": "x"})
    assert out == {"sources": {"microphone": False, "computer_audio": True}, "custom": 1,
                   "audio": {"mic_source": "x"}}
    assert raw["sources"]["microphone"] is True


def test_config_save_roundtrip(tmp_path):
    p = tmp_path / "c" / "config.json"
    cfg = config.save({"sources": {"microphone": False}, "mine": "kept"}, p)
    again = config.load(p)
    assert again == cfg and again.raw["mine"] == "kept"


# --- session -------------------------------------------------------------------


def test_session_name_collision():
    t = datetime(2026, 11, 30, 14, 15)
    assert session.session_name(t, set()) == "2026.11.30-1415"
    assert session.session_name(t, {"2026.11.30-1415", "2026.11.30-1415-2"}) == "2026.11.30-1415-3"
    assert session.is_session_name("2026.11.30-1415-3")
    assert not session.is_session_name("notes")


@pytest.mark.parametrize(
    "names,enabled,state",
    [(set(), True, session.State.EMPTY),
     ({"mic.ogg"}, True, session.State.NEEDS_RECOVERY),
     ({"mic.ogg", "meta.json"}, True, session.State.NEEDS_MIX),
     ({"mic.ogg", "meta.json", "mixed.m4a"}, True, session.State.NEEDS_TRANSCRIPT),
     ({"mic.ogg", "meta.json", "mixed.m4a"}, False, session.State.DONE),
     # readable transcript without the JSON marker is not done
     ({"mic.ogg", "meta.json", "mixed.m4a", "transcript.md.txt"}, True, session.State.NEEDS_TRANSCRIPT),
     ({"system.ogg", "meta.json", "mixed.m4a", "transcript.json"}, True, session.State.DONE)],
)
def test_classify(names, enabled, state):
    assert session.classify(names, enabled) is state


def test_recent_label():
    assert session.recent_label("2026.12.04-1014", 2981, True) == "2026-12-04 10:14 · 49:41"
    assert session.recent_label("2026.12.04-1014-2", None, False) == "2026-12-04 10:14 (2) · pending"


def test_describe_session_on_disk(tmp_path):
    d = tmp_path / "2026.12.04-1014"
    d.mkdir()
    (d / "mic.ogg").write_bytes(b"x")
    assert session.describe(d, True) == "2026-12-04 10:14 · pending"  # crashed: no meta.json yet
    t = datetime(2026, 12, 4, 10, 14, tzinfo=UTC)
    m = session.Meta(t, t + timedelta(seconds=75), {"mic": "mic.ogg"}, {"mic": 0}, {"microphone": True})
    session.write_json_atomic(d / "meta.json", m.to_dict())
    for f in ("mixed.m4a", "transcript.json"):
        (d / f).write_text("{}")
    assert session.describe(d, True) == "2026-12-04 10:14 · 1:15"


def test_meta_roundtrip_and_recovered():
    tz = UTC
    m = session.Meta(datetime(2026, 1, 1, tzinfo=tz), datetime(2026, 1, 1, 0, 1, 5, tzinfo=tz),
                     {"mic": "mic.ogg"}, {"mic": 0}, {"microphone": True, "computer_audio": False})
    d = m.to_dict()
    assert d["duration_seconds"] == 65 and "recovered" not in d
    assert session.meta_from_dict(d) == m
    r = session.recovered_meta(m.started, {"mic": 10.0, "system": 12.5}, {"system": 113})
    assert r.recovered and r.start_offset_ms == {"mic": 0, "system": 113}
    assert r.ended - r.started == timedelta(seconds=12.5)


def test_meta_malformed():
    with pytest.raises(ValueError):
        session.meta_from_dict({"started": "x"})


# --- capture -------------------------------------------------------------------

FFMPEG_LOG = """\
Input #0, pulse, from 'alsa_input.usb-mic':
  Duration: N/A, start: 1796042021.339572, bitrate: 1536 kb/s
  Stream #0:0: Audio: pcm_s16le, 48000 Hz, stereo, s16, 1536 kb/s, start 1796042021.339572
Input #1, pulse, from 'alsa_output.usb-headset.monitor':
  Duration: N/A, start: 1796042021.452737, bitrate: 1536 kb/s
"""


def test_input_starts_and_offsets():
    starts = capture.input_starts(FFMPEG_LOG)
    assert starts == {0: 1796042021.339572, 1: 1796042021.452737}
    by_track = capture.track_starts(["mic", "system"], starts)
    assert capture.start_offsets_ms(["mic", "system"], by_track) == {"mic": 0, "system": 113}
    assert capture.start_offsets_ms(["mic"], {}) == {"mic": 0}
    # video joins the same clock; here it started first
    with_video = {**by_track, "video": 1796042021.300000}
    assert capture.start_offsets_ms(["mic", "system", "video"], with_video) == {"mic": 40, "system": 153, "video": 0}


def test_record_command_maps_each_input_to_its_file(tmp_path):
    srcs = capture.plan_sources(True, True, "micsrc", "outsink")
    assert [s.device for s in srcs] == ["micsrc", "outsink.monitor"]
    cmd = capture.record_command(srcs, tmp_path)
    assert cmd.count("-i") == 2
    # input 0 (mic) is written to mic.ogg, input 1 (system) to system.ogg
    assert cmd[cmd.index("0:a"):cmd.index("1:a")][-2] == str(tmp_path / "mic.ogg")
    assert cmd[-1] == str(tmp_path / "system.ogg")
    only_sys = capture.record_command(capture.plan_sources(False, True, "m", "s"), tmp_path)
    assert str(tmp_path / "mic.ogg") not in only_sys
    with pytest.raises(ValueError):
        capture.record_command((), tmp_path)


# --- mixdown -------------------------------------------------------------------


def test_mix_command_delays_and_mixes(tmp_path):
    cmd = mixdown.mix_command([(tmp_path / "mic.ogg", 0), (tmp_path / "system.ogg", 113)], tmp_path / "o.m4a")
    graph = cmd[cmd.index("-filter_complex") + 1]
    assert "[0:a]adelay=0:all=1" in graph and "[1:a]adelay=113:all=1" in graph
    assert "amix=inputs=2" in graph
    single = mixdown.mix_command([(tmp_path / "mic.ogg", 0)], tmp_path / "o.m4a")
    assert "amix" not in single[single.index("-filter_complex") + 1]
    assert cmd[cmd.index("-b:a") + 1] == "96k"


@pytest.mark.parametrize("src,out,same", [(900, 900, True), (900, 899, False), (0, 0, False)])
def test_same_video(src, out, same):
    assert mixdown.same_video(src, out) is same


# --- transcript ----------------------------------------------------------------


def test_transcript_shift_merge_render():
    mic = transcript.from_track("mic", [(0.5, 1.0, " hi "), (3.0, 4.0, "  ")], offset_ms=0)
    sys_ = transcript.from_track("system", [(0.2, 2.0, "hello there")], offset_ms=500)
    assert [s.text for s in mic] == ["hi"]  # blank dropped
    merged = transcript.merge({"mic": mic, "system": sys_})
    assert [(s.speaker, s.start_ms) for s in merged] == [("mic", 500), ("system", 700)]
    md = transcript.render(merged, "2026.11.30-1415")
    assert md.splitlines()[0] == "# 2026.11.30-1415"
    assert "**[00:00:00] Mic:** hi" in md and "**[00:00:00] System:** hello there" in md
    d = transcript.to_dict(merged, "parakeet", "m", "now")
    assert d["segments"][1] == {"speaker": "system", "start_ms": 700, "end_ms": 2500, "text": "hello there"}


def _timed(speaker, start_s, end_s, text):
    return transcript.Segment(speaker, int(start_s * 1000), int(end_s * 1000), text)


def test_paragraphs_join_one_speakers_consecutive_segments():
    segs = [_timed("mic", 0, 1, "Ciao,"), _timed("mic", 1.5, 3, "come va?"),  # 0.5 s pause: joined
            _timed("system", 3.2, 4, "Bene."),                            # other speaker: new paragraph
            _timed("mic", 4.5, 5, "Allora"), _timed("mic", 8.6, 9, "partiamo.")]  # 3.6 s pause: split
    paras = transcript.paragraphs(segs)
    assert [(p.speaker, p.start_ms, p.end_ms, p.text) for p in paras] == [
        ("mic", 0, 3000, "Ciao, come va?"), ("system", 3200, 4000, "Bene."),
        ("mic", 4500, 5000, "Allora"), ("mic", 8600, 9000, "partiamo.")]


def test_paragraphs_cap_length_so_timestamps_recur():
    segs = [_timed("system", i * 10, i * 10 + 9, f"s{i}") for i in range(13)]  # 130 s, 1 s pauses
    paras = transcript.paragraphs(segs)
    assert [p.start_ms for p in paras] == [0, 60_000, 120_000]
    assert all(p.end_ms - p.start_ms <= 60_000 for p in paras)
    assert " ".join(p.text for p in paras) == " ".join(s.text for s in segs)  # nothing lost


def test_srt_time():
    assert transcript.srt_time(3_723_456) == "01:02:03,456"
    assert transcript.srt_time(0) == "00:00:00,000"


def test_cues_split_long_segments_and_keep_short_ones():
    short = _timed("mic", 1, 2, "Sì, va bene.")
    words = " ".join(f"parola{i:02d}" for i in range(20))  # 179 characters: 3 cues
    long = _timed("system", 10, 20, words)
    cs = transcript.cues([short, long])
    assert cs[0] == short
    rest = cs[1:]
    sizes = [len(c.text) for c in rest]
    assert len(rest) == 3 and max(sizes) <= transcript.CUE_MAX_CHARS
    assert min(sizes) >= max(sizes) / 2  # balanced: no one-word tail
    assert " ".join(c.text for c in rest) == words
    assert rest[0].start_ms == 10_000 and rest[-1].end_ms == 20_000
    assert rest[0].end_ms == rest[1].start_ms  # contiguous
    assert all(c.speaker == "system" for c in rest)


def test_render_srt():
    srt = transcript.render_srt([_timed("mic", 0.5, 1.25, "ciao"), _timed("system", 61, 62, "buongiorno")])
    assert srt == ("1\n00:00:00,500 --> 00:00:01,250\nMic: ciao\n\n"
                   "2\n00:01:01,000 --> 00:01:02,000\nSystem: buongiorno\n")


def test_render_uses_paragraphs():
    md = transcript.render([_timed("mic", 0, 1, "a"), _timed("mic", 1.2, 2, "b")], "t")
    assert "**[00:00:00] Mic:** a b" in md


# --- limits --------------------------------------------------------------------


def test_limit_end_extend_and_cap():
    cfg = config.from_dict({"max_recording_hours": 2})
    lim = recording.limit_for(cfg, None)
    assert lim.end_s() == 7200
    lim = recording.limit_for(cfg, 3600)
    assert lim.remaining(3000) == 600
    ext = lim.extended(900, elapsed=3000)
    assert ext.user_s == 4500 and not ext.warned
    big = recording.limit_for(cfg, 7000).extended(3600, elapsed=6900)
    assert big.end_s() == 10600  # an explicit extension lifts the backstop
    assert recording.limit_for(config.from_dict({"max_recording_hours": 0}), None).end_s() is None


def test_check_limit_label_warn_once_and_stop():
    lim = recording.Limit(user_s=3600, cap_s=None)
    early = recording.check_limit(lim, 3000)  # 10 min left: before the warning window
    assert early.action is recording.LimitAction.NONE and early.limit == lim
    assert early.label == "10:00"
    first = recording.check_limit(lim, 3400)
    assert first.action is recording.LimitAction.WARN and first.limit.warned
    assert first.label == "3:20"
    again = recording.check_limit(first.limit, 3500)
    assert again.action is recording.LimitAction.NONE  # warned only once
    assert recording.check_limit(first.limit, 3600).action is recording.LimitAction.STOP


def test_check_limit_backstop_has_no_label_and_no_limit_does_nothing():
    cap_only = recording.check_limit(recording.Limit(user_s=None, cap_s=7200), 100)
    assert cap_only.label == "" and cap_only.action is recording.LimitAction.NONE
    off = recording.check_limit(recording.Limit(None, None), 10**6)
    assert off == recording.LimitCheck(recording.Limit(None, None), recording.LimitAction.NONE, "")


# --- recording plan ---------------------------------------------------------------


def _cfg(mic=True, system=True, echo_on=False):
    return config.from_dict({"sources": {"microphone": mic, "computer_audio": system},
                             "echo_cancellation": echo_on})


def test_plan_audio_plain():
    plan = recording.plan_audio(_cfg(), "mic0", "sink0", cancel_echo=False)
    assert [(s.track, s.device) for s in plan.sources] == [("mic", "mic0"), ("system", "sink0.monitor")]
    assert plan.echo_masters is None


def test_plan_audio_with_echo_records_the_canceller():
    plan = recording.plan_audio(_cfg(), "mic0", "sink0", cancel_echo=True)
    assert plan.sources[0].device == echo.EC_SOURCE
    assert plan.echo_masters == ("mic0", "sink0")
    # no mic, nothing to cancel
    assert recording.plan_audio(_cfg(mic=False), "", "sink0", cancel_echo=True).echo_masters is None


@pytest.mark.parametrize("mic,system,echo_mode,needed", [
    (True, True, False, True), (True, False, False, False),
    (True, False, True, True), (False, False, True, False),
    (True, False, "auto", True),  # auto must look at the output device
    (False, False, "auto", False),
])
def test_needs_default_sink(mic, system, echo_mode, needed):
    assert recording.needs_default_sink(_cfg(mic, system, echo_mode)) is needed


def test_check_mic():
    recording.check_mic("mic0", ["mic0", "sink0.monitor"])
    with pytest.raises(ValueError, match="'micx' not found"):
        recording.check_mic("micx", ["mic0"])


def test_start_refuses_missing_mic_before_anything_else(tmp_path, monkeypatch):
    monkeypatch.setattr(capture, "list_names", lambda kind: ["real_mic"])

    def unexpected(*_):
        raise AssertionError("must not get this far")

    monkeypatch.setattr(echo, "enable", unexpected)
    monkeypatch.setattr(capture, "Recorder", unexpected)
    cfg = config.from_dict({"recordings_dir": str(tmp_path / "rec"), "audio": {"mic_source": "typo_mic"}})
    with pytest.raises(ValueError, match="'typo_mic' not found"):
        recording.start(cfg)
    assert not (tmp_path / "rec").exists()


def test_stopped_meta_offsets_only_for_present_tracks():
    t0 = datetime(2026, 11, 30, 14, 15, tzinfo=UTC)
    meta = recording.stopped_meta(
        t0, t0 + timedelta(seconds=90), ["mic", "video"],
        {"mic": 100.25, "system": 100.0, "video": 100.5},
        {"microphone": True, "computer_audio": True, "video": True},
    )
    assert meta.files == {"mic": "mic.ogg", "video": "video.mkv"}
    assert meta.start_offset_ms == {"mic": 0, "video": 250}  # system.ogg empty: not the reference
    assert meta.duration_seconds == 90


def test_failed_start_undoes_echo_and_removes_folder(tmp_path, monkeypatch):
    undone = []
    monkeypatch.setattr(capture, "default_source", lambda: "mic0")
    monkeypatch.setattr(capture, "default_sink", lambda: "sink0")
    monkeypatch.setattr(capture, "list_names", lambda kind: ["mic0"])
    monkeypatch.setattr(echo, "enable", lambda m, s: echo.EchoSetup("42", s, echo.EC_SOURCE))
    monkeypatch.setattr(echo, "disable", undone.append)

    def broken(*_):
        raise RuntimeError("ffmpeg missing")

    monkeypatch.setattr(capture, "Recorder", broken)
    cfg = config.from_dict({"recordings_dir": str(tmp_path), "echo_cancellation": True})
    with pytest.raises(RuntimeError, match="ffmpeg missing"):
        recording.start(cfg)
    assert undone == [echo.EchoSetup("42", "sink0", echo.EC_SOURCE)]
    assert list(tmp_path.iterdir()) == []


def test_levels():
    import numpy as np

    x = np.zeros((4800, 2), np.float32)
    x[:, 0] = 0.5
    (p0, r0), (p1, _) = levels(x)
    assert round(p0, 1) == -6.0 and round(r0, 1) == -6.0 and p1 < -150


def test_echo_inputs_on_selects_by_sink():
    from trailmix import echo

    sinks = "531\theadset\tPipeWire\ts16le\n540\ttrailmix_ec_sink\tPipeWire\tf32le\n"
    inputs = "7\t531\t-\tPipeWire\tf32le\n8\t533\t-\tPipeWire\tf32le\n9\t540\t-\tPipeWire\tf32le\n"
    assert echo.inputs_on(inputs, sinks, "headset") == ["7"]
    assert echo.inputs_on(inputs, sinks, "trailmix_ec_sink") == ["9"]
    assert echo.inputs_on(inputs, sinks, "missing") == []


# --- video ----------------------------------------------------------------------


def test_classify_with_video():
    base = {"meta.json", "video.mkv"}
    assert session.classify({"video.mkv"}, True) is session.State.NEEDS_RECOVERY
    assert session.classify(base, True) is session.State.NEEDS_REMUX  # video only: no mix, no transcript
    assert session.classify(base | {"mixed.mp4"}, True) is session.State.DONE
    audio = base | {"mic.ogg"}
    assert session.classify(audio, True) is session.State.NEEDS_MIX
    assert session.classify(audio | {"mixed.m4a"}, True) is session.State.NEEDS_REMUX
    assert session.classify(audio | {"mixed.m4a", "mixed.mp4"}, True) is session.State.NEEDS_TRANSCRIPT
    # video.mkv removed after a verified remux: mixed.mp4 alone is the video
    assert session.classify({"meta.json", "mixed.mp4"}, True) is session.State.DONE
    done_audio = {"meta.json", "mic.ogg", "mixed.m4a", "mixed.mp4"}
    assert session.classify(done_audio, True) is session.State.NEEDS_TRANSCRIPT
    assert session.classify(done_audio | {"transcript.json"}, True) is session.State.DONE


def test_audio_files_excludes_video():
    t = datetime(2026, 1, 1, tzinfo=UTC)
    m = session.Meta(t, t, {"mic": "mic.ogg", "video": "video.mkv"}, {}, {})
    assert session.audio_files(m) == {"mic": "mic.ogg"}


def test_first_frame_wallclock():
    log = "encoder: vah265enc (hevc), 30 fps\nfirst_frame_wallclock: 1796045561.319050\n"
    assert session.first_frame_wallclock(log) == 1796045561.31905
    assert session.first_frame_wallclock("encoder: x\n") is None


def test_remux_command(tmp_path):
    v, a, o = tmp_path / "video.mkv", tmp_path / "mixed.m4a", tmp_path / "o.mp4"
    cmd = mixdown.remux_command(v, 250, "hevc", a, o)
    assert cmd[cmd.index("-itsoffset") + 1] == "0.250"
    assert cmd.index("-itsoffset") < cmd.index(str(v))  # applies to the video input only
    assert cmd[cmd.index("-tag:v") + 1] == "hvc1" and "1:a:0" in cmd
    plain = mixdown.remux_command(v, 0, "h264", None, o)
    assert "-itsoffset" not in plain and "-tag:v" not in plain and "1:a:0" not in plain


# --- portal / failed starts -----------------------------------------------------


def test_portal_request_path():
    from trailmix import portal

    assert portal.request_path(":1.604", "trailmix_ab") == "/org/freedesktop/portal/desktop/request/1_604/trailmix_ab"


def test_portal_bus_is_kept_alive():
    """Regression: Gio holds the shared bus weakly; a dropped connection made the
    portal close the ScreenCast session milliseconds after Start."""
    from trailmix import portal

    assert portal._bus.cache_info().maxsize is None  # functools.cache: one held reference


def test_failed_start_removes_only_media_free_folder(tmp_path):
    empty = tmp_path / "a"
    empty.mkdir()
    (empty / "video.mkv").write_bytes(b"")
    (empty / "video.log").write_text("encoder: x\n")
    recording._remove_if_no_media(empty)
    assert not empty.exists()
    kept = tmp_path / "b"
    kept.mkdir()
    (kept / "mic.ogg").write_bytes(b"OggS")
    recording._remove_if_no_media(kept)
    assert (kept / "mic.ogg").exists()


def test_notify_with_button_is_transient():
    from trailmix import notify

    with_button = notify.command("t", "b", with_action=True)
    assert "--transient" in with_button and "--action=open=Open folder" in with_button
    assert with_button[-2:] == ["t", "b"]  # options before the positional title/body
    assert not any(a.startswith(("--transient", "--action")) for a in notify.command("t", "b", with_action=False))


# --- echo auto mode ------------------------------------------------------------------


@pytest.mark.parametrize("value,mode", [(None, "auto"), ("auto", "auto"), (True, "on"), (False, "off")])
def test_config_echo_modes(value, mode):
    d = {} if value is None else {"echo_cancellation": value}
    assert config.from_dict(d).echo_cancellation == mode


@pytest.mark.parametrize("bad", ["yes", "on", 1])
def test_config_echo_rejects(bad):
    with pytest.raises(config.ConfigError, match="echo_cancellation"):
        config.from_dict({"echo_cancellation": bad})


def test_echo_config_value_roundtrips():
    for mode in config.ECHO_MODES:
        raw = config.patched({}, {"echo_cancellation": config.echo_config_value(mode)})
        assert config.from_dict(raw).echo_cancellation == mode


# Trimmed from `pactl -f json list sinks` / `sources` on the test laptop.
LAPTOP, H340, C920 = "alsa_card.pci-skl_hda_dsp_generic", "alsa_card.usb-Logitech_H340", "alsa_card.usb-C920"
SINKS = [
    {"name": "alsa_output.usb-Logitech_H340", "active_port": "analog-output",
     "ports": [{"name": "analog-output", "type": "Analog"}],
     "properties": {"device.form_factor": "headset", "device.bus": "usb", "device.name": H340}},
    {"name": "alsa_output.pci.HiFi__Speaker__sink", "active_port": "[Out] Speaker",
     "ports": [{"name": "[Out] Speaker", "type": "Speaker"}], "properties": {"device.bus": "pci", "device.name": LAPTOP}},
    {"name": "alsa_output.pci.HiFi__HDMI1__sink", "active_port": "[Out] HDMI1",
     "ports": [{"name": "[Out] HDMI1", "type": "HDMI"}], "properties": {"device.name": LAPTOP}},
    {"name": "alsa_output.pci.jack", "active_port": "[Out] Headphones",
     "ports": [{"name": "[Out] Speaker", "type": "Speaker"}, {"name": "[Out] Headphones", "type": "Headphones"}],
     "properties": {"device.form_factor": "internal", "device.name": LAPTOP}},
    {"name": "usb_dac", "active_port": "analog-output",
     "ports": [{"name": "analog-output", "type": "Analog"}], "properties": {}},
]
SOURCES = [
    {"name": "alsa_input.pci.HiFi__Mic1__source", "properties": {"device.name": LAPTOP}},
    {"name": "alsa_input.usb-C920", "properties": {"device.form_factor": "webcam", "device.name": C920}},
    {"name": "alsa_input.usb-Logitech_H340", "properties": {"device.form_factor": "headset", "device.name": H340}},
    {"name": "virtual_mic", "properties": {}},
]
BUILTIN_MIC = echo.mic_from_pactl(SOURCES, "alsa_input.pci.HiFi__Mic1__source")


def test_output_and_mic_from_pactl():
    out = echo.output_from_pactl(SINKS, "alsa_output.pci.jack")
    assert out == echo.Output("alsa_output.pci.jack", "Headphones", "internal", LAPTOP)
    assert echo.output_from_pactl(SINKS, "missing") is None
    assert echo.mic_from_pactl(SOURCES, "alsa_input.usb-C920") == echo.Mic("alsa_input.usb-C920", C920)
    assert echo.mic_from_pactl(SOURCES, "missing") is None


@pytest.mark.parametrize("sink,on", [
    ("alsa_output.usb-Logitech_H340", False),        # form factor headset
    ("alsa_output.pci.HiFi__Speaker__sink", True),   # port type Speaker, mic on the same card
    ("alsa_output.pci.HiFi__HDMI1__sink", True),     # monitor or TV speakers, same card as the mic
    ("alsa_output.pci.jack", False),                 # port type beats form factor
    ("usb_dac", False),                              # can't tell: off
    ("missing", False),
])
def test_decide_auto_with_the_builtin_mic(sink, on):
    d = echo.decide("auto", echo.output_from_pactl(SINKS, sink), BUILTIN_MIC)
    assert d.on is on and d.reason.startswith("auto:")


@pytest.mark.parametrize("mic,on,says", [
    ("alsa_input.pci.HiFi__Mic1__source", True, "part of the same device"),
    ("alsa_input.usb-C920", False, "alsa_input.usb-C920 is a separate device"),   # measured: no echo reaches it
    ("virtual_mic", False, "set echo_cancellation to true if the mic hears"),     # no device.name: can't tell
    ("missing", False, "can't tell whether the mic"),
])
def test_decide_auto_on_speakers_needs_the_mic_on_the_same_device(mic, on, says):
    speaker = echo.output_from_pactl(SINKS, "alsa_output.pci.HiFi__Speaker__sink")
    d = echo.decide("auto", speaker, echo.mic_from_pactl(SOURCES, mic))
    assert d.on is on and says in d.reason


def test_decide_unknown_says_how_to_override():
    d = echo.decide("auto", echo.output_from_pactl(SINKS, "usb_dac"), BUILTIN_MIC)
    assert "set echo_cancellation to true" in d.reason


def test_decide_explicit_modes_ignore_the_devices():
    speaker = echo.output_from_pactl(SINKS, "alsa_output.pci.HiFi__Speaker__sink")
    assert not echo.decide("off", speaker, BUILTIN_MIC).on
    assert echo.decide("on", None, None).on
    assert echo.decide("on", None, None).label == "echo cancellation on"


def test_auto_falls_back_to_off_when_pactl_cannot_describe_the_output(monkeypatch):
    import subprocess

    def old_pactl(_sink):
        raise subprocess.CalledProcessError(1, ["pactl", "-f", "json"])

    monkeypatch.setattr(echo, "output_info", old_pactl)
    d = recording._echo_decision(config.from_dict({}), "sink0", "mic0")
    assert not d.on and "couldn't read what sink0 and mic0 are" in d.reason


# --- filler segments -------------------------------------------------------------


def _seg(text: str) -> transcript.Segment:
    return transcript.Segment("mic", 0, 500, text)


@pytest.mark.parametrize("text", ["Yeah.", "Mm-hmm.", "okay", "Yeah, yeah.", "See.", "Say.", "Uh, mm.", "Right?", "Oh.", "Hm.", "Alright."])
def test_filler_only_segments_are_fillers(text):
    assert transcript.is_filler(text)


@pytest.mark.parametrize("text", ["Sì.", "No.", "Perfetto.", "Va bene.", "Yes.", "Yeah, so we start", "So.", "Sure.", ""])
def test_real_short_replies_are_kept(text):
    assert not transcript.is_filler(text)


def test_drop_fillers_keeps_order_and_counts():
    segs = [_seg("Yeah."), _seg("Sì, sì."), _seg("Mm-hmm."), _seg("Perfetto.")]
    kept, dropped = transcript.drop_fillers(segs)
    assert [s.text for s in kept] == ["Sì, sì.", "Perfetto."] and dropped == 2


def test_config_drop_fillers():
    assert config.from_dict({}).drop_fillers
    assert not config.from_dict({"transcription": {"drop_fillers": False}}).drop_fillers

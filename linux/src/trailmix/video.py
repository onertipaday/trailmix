"""Screen/window video: a PipeWire stream from the ScreenCast portal, encoded by
GStreamer into video.mkv while recording.

Matroska is written incrementally, so everything up to a crash stays readable
(upstream's MP4 is lost without finalization). The playable mixed.mp4 is
built after stop by `mixdown.remux_video`, without re-encoding.

The wallclock time of the first frame is written to video.log, which puts
the video on the same clock as the audio inputs (see capture.input_starts).
"""

import threading
import time
from dataclasses import dataclass
from pathlib import Path

import gi

gi.require_version("Gst", "1.0")
from gi.repository import GLib, Gst  # noqa: E402

from trailmix import session  # noqa: E402

Gst.init(None)


@dataclass(frozen=True)
class Encoder:
    element: str  # GStreamer element name
    codec: str  # "hevc" | "h264"
    props: str = ""


# Preference order per requested codec. VA-API first: it runs on the iGPU and
# leaves a discrete GPU idle. x265enc is absent from the HEVC list because it
# is too slow for live 30 fps capture on a laptop; HEVC falls back to H.264.
ENCODERS = {
    "hevc": [
        Encoder("vah265enc", "hevc", "rate-control=cqp qpi=26 qpp=28"),
        Encoder("nvh265enc", "hevc", "rc-mode=constqp qp-const=26"),
    ],
    "h264": [
        Encoder("vah264enc", "h264", "rate-control=cqp qpi=24 qpp=26"),
        Encoder("nvh264enc", "h264", "rc-mode=constqp qp-const=24"),
    ],
}
SOFTWARE_FALLBACK = Encoder("x264enc", "h264", "speed-preset=veryfast tune=zerolatency key-int-max=60 quantizer=23")
PARSERS = {"hevc": "h265parse", "h264": "h264parse"}


def candidates(codec: str) -> list[Encoder]:
    if codec not in ENCODERS:
        raise ValueError(f"capture.codec must be 'hevc' or 'h264', got {codec!r}")
    others = [e for c, encs in ENCODERS.items() if c != codec for e in encs]
    return [*ENCODERS[codec], *others, SOFTWARE_FALLBACK]


def pipeline_description(source: str, encoder: Encoder, fps: int, out: Path) -> str:
    """gst-launch syntax. `source` produces raw video and must be named `src`."""
    return (
        f"{source} ! videorate ! video/x-raw,framerate={fps}/1 ! "
        "videoconvert ! video/x-raw,format=NV12 ! queue max-size-time=2000000000 ! "
        f"{encoder.element} {encoder.props} name=enc ! {PARSERS[encoder.codec]} ! "
        f'matroskamux name=mux ! filesink location="{out}" sync=false'
    )


def portal_source(fd: int, node_id: int) -> str:
    """The portal's stream, and nothing else.

    node.dont-fallback: if the node is missing, fail instead of letting the
    session manager link the default video source (a webcam) in its place.
    node.dont-reconnect: same if the stream goes away mid-recording.
    """
    props = '"props,node.dont-fallback=(boolean)true,node.dont-reconnect=(boolean)true"'
    return (
        f"pipewiresrc fd={fd} path={node_id} stream-properties={props} "
        "do-timestamp=true keepalive-time=1000 always-copy=true name=src"
    )


# --- I/O ---------------------------------------------------------------------


def encoder_works(enc: Encoder) -> bool:
    """Instantiating isn't enough (NVENC without CUDA libs exists but fails): encode 5 frames."""
    if Gst.ElementFactory.find(enc.element) is None:
        return False
    desc = (
        "videotestsrc num-buffers=5 ! video/x-raw,width=320,height=240,framerate=30/1 ! "
        f"videoconvert ! video/x-raw,format=NV12 ! {enc.element} {enc.props} ! fakesink"
    )
    try:
        pipe = Gst.parse_launch(desc)
    except GLib.Error:
        return False
    pipe.set_state(Gst.State.PLAYING)
    msg = pipe.get_bus().timed_pop_filtered(10 * Gst.SECOND, Gst.MessageType.EOS | Gst.MessageType.ERROR)
    pipe.set_state(Gst.State.NULL)
    return msg is not None and msg.type == Gst.MessageType.EOS


_chosen: dict[str, Encoder] = {}
_chosen_lock = threading.Lock()


def pick_encoder(codec: str) -> Encoder:
    with _chosen_lock:
        if codec not in _chosen:
            found = next((e for e in candidates(codec) if encoder_works(e)), None)
            if found is None:
                tried = ", ".join(e.element for e in candidates(codec))
                raise RuntimeError(f"no working video encoder (tried {tried})")
            _chosen[codec] = found
        return _chosen[codec]


class VideoRecorder:
    """A running GStreamer capture. Stateful: owns a pipeline for the recording's lifetime."""

    def __init__(self, source: str, codec: str, fps: int, session_dir: Path):
        self.encoder = pick_encoder(codec)
        self.out = session_dir / session.VIDEO
        self.log_path = session_dir / session.VIDEO_LOG
        self.pipeline = Gst.parse_launch(pipeline_description(source, self.encoder, fps, self.out))
        self._log(f"encoder: {self.encoder.element} ({self.encoder.codec}), {fps} fps")
        self.first_frame: float | None = None
        self.pipeline.get_by_name("src").get_static_pad("src").add_probe(Gst.PadProbeType.BUFFER, self._on_buffer)
        if self.pipeline.set_state(Gst.State.PLAYING) == Gst.StateChangeReturn.FAILURE:
            raise RuntimeError(f"video pipeline would not start: {self.error() or 'unknown error'}")

    def _log(self, line: str) -> None:
        with self.log_path.open("a") as f:
            f.write(line + "\n")

    def _on_buffer(self, pad: Gst.Pad, info: Gst.PadProbeInfo) -> Gst.PadProbeReturn:
        self.first_frame = time.time()
        self._log(f"first_frame_wallclock: {self.first_frame:.6f}")
        return Gst.PadProbeReturn.REMOVE

    def wait_started(self, timeout_s: float = 5.0) -> str | None:
        """Wait for the first frame. Returns the error if the pipeline failed first.

        A source that sends nothing within the timeout (a static window may not
        redraw) is not an error: capture continues and frames come on change.
        """
        deadline = time.monotonic() + timeout_s
        while self.first_frame is None and time.monotonic() < deadline:
            if err := self.error():
                return err
            time.sleep(0.05)
        return self.error()

    def error(self) -> str | None:
        msg = self.pipeline.get_bus().pop_filtered(Gst.MessageType.ERROR)
        if msg is None:
            return None
        err, debug = msg.parse_error()
        return f"{err.message} ({debug})" if debug else err.message

    def stop(self, timeout_s: float = 10.0) -> bool:
        """EOS lets the muxer close the file properly. Returns False on timeout/error."""
        self.pipeline.send_event(Gst.Event.new_eos())
        msg = self.pipeline.get_bus().timed_pop_filtered(
            int(timeout_s * Gst.SECOND), Gst.MessageType.EOS | Gst.MessageType.ERROR
        )
        self.pipeline.set_state(Gst.State.NULL)
        ok = msg is not None and msg.type == Gst.MessageType.EOS
        if not ok:
            detail = msg.parse_error()[0].message if msg is not None else "no EOS within timeout"
            self._log(f"stop: {detail}")
        return ok

    def release(self) -> None:
        """Tear the pipeline down without waiting for EOS (error paths). Idempotent."""
        self.pipeline.set_state(Gst.State.NULL)

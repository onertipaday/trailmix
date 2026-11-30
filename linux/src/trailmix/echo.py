"""Optional echo cancellation with PipeWire's module-echo-cancel (WebRTC AEC).

Linux has no per-app voice-processing switch like macOS. The canceller needs
the playback signal as its reference, so while recording the default output
is pointed at the canceller's sink (which forwards to the real one) and
current playback streams are moved there; on stop everything is moved back
and the module unloaded. Off by default: with headphones it buys nothing.
"""

from dataclasses import dataclass

from trailmix.capture import pactl

EC_SOURCE = "trailmix_ec_source"
EC_SINK = "trailmix_ec_sink"


@dataclass(frozen=True)
class EchoSetup:
    module_id: str
    previous_sink: str
    mic_source: str  # what to record the mic from


def load_args(source_master: str, sink_master: str) -> list[str]:
    return [
        "load-module", "module-echo-cancel", "aec_method=webrtc",
        f"source_master={source_master}", f"sink_master={sink_master}",
        f"source_name={EC_SOURCE}", f"sink_name={EC_SINK}",
    ]


def inputs_on(sink_inputs: str, sinks: str, sink_name: str) -> list[str]:
    """Sink-input ids playing to `sink_name`, from `pactl list short` outputs."""
    ids = {cols[1]: cols[0] for cols in (ln.split("\t") for ln in sinks.splitlines()) if len(cols) > 1}
    sink_id = ids.get(sink_name)
    return [
        cols[0] for cols in (ln.split("\t") for ln in sink_inputs.splitlines())
        if len(cols) > 1 and cols[1] == sink_id
    ]


def _move_all(from_sink: str, to_sink: str) -> None:
    for idx in inputs_on(pactl("list", "short", "sink-inputs"), pactl("list", "short", "sinks"), from_sink):
        pactl("move-sink-input", idx, to_sink)


def enable(source_master: str, sink_master: str) -> EchoSetup:
    previous_default = pactl("get-default-sink")
    module_id = pactl(*load_args(source_master, sink_master))
    pactl("set-default-sink", EC_SINK)
    _move_all(previous_default, EC_SINK)
    return EchoSetup(module_id, previous_default, EC_SOURCE)


def disable(setup: EchoSetup) -> None:
    pactl("set-default-sink", setup.previous_sink)
    _move_all(EC_SINK, setup.previous_sink)
    pactl("unload-module", setup.module_id)


def stale_module_ids() -> list[str]:
    """Canceller modules left behind by a trailmix that died mid-recording."""
    return [
        line.split("\t")[0]
        for line in pactl("list", "short", "modules").splitlines()
        if "module-echo-cancel" in line and f"source_name={EC_SOURCE}" in line
    ]


def remove_stale() -> list[str]:
    ids = stale_module_ids()
    for module_id in ids:
        pactl("unload-module", module_id)
    return ids

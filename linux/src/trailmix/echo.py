"""Optional echo cancellation with PipeWire's module-echo-cancel (WebRTC AEC).

Linux has no per-app voice-processing switch like macOS. The canceller needs
the playback signal as its reference, so while recording the default output
is pointed at the canceller's sink (which forwards to the real one) and
current playback streams are moved there; on stop everything is moved back
and the module unloaded.

In "auto" mode the canceller runs only when the call is heard out loud and
the mic is part of the same device as the speakers (same `device.name`:
the built-in mic with the laptop speakers, a USB speakerphone). Both are
read once, at Start, from what PipeWire reports (the output's active port
type first, then its form factor). With headphones there is no echo to
cancel. Measured on the test laptop: the built-in mic picked up the
speakers clearly, a separate webcam mic didn't, and the canceller garbles
the user's voice while the far side talks, so it is only worth it where
the echo is real.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from trailmix.capture import pactl

EC_SOURCE = "trailmix_ec_source"
EC_SINK = "trailmix_ec_sink"


@dataclass(frozen=True)
class EchoSetup:
    module_id: str
    previous_sink: str
    mic_source: str  # what to record the mic from


# PulseAudio port types and form factors (PipeWire reports the same names).
_PRIVATE_PORTS = {"Headphones", "Headset", "Handset", "Earpiece", "Handsfree"}
_LOUD_PORTS = {"Speaker", "HDMI", "TV", "Car", "HiFi"}
_PRIVATE_FORMS = {"headphone", "headset", "handset", "hands-free"}
_LOUD_FORMS = {"speaker", "tv", "car", "hifi", "portable"}


@dataclass(frozen=True)
class Output:
    """What PipeWire says about the output device the call plays on."""

    name: str
    port_type: str | None
    form_factor: str | None
    device: str | None  # PipeWire device.name: the card it belongs to


@dataclass(frozen=True)
class Mic:
    name: str
    device: str | None


@dataclass(frozen=True)
class Decision:
    on: bool
    reason: str

    @property
    def label(self) -> str:
        """Short form for the tray status line."""
        return "echo cancellation " + ("on" if self.on else "off")


def output_from_pactl(sinks: Sequence[Mapping[str, Any]], name: str) -> Output | None:
    """`name` from `pactl -f json list sinks` output; None if there is no such sink."""
    for sink in sinks:
        if sink.get("name") != name:
            continue
        active = sink.get("active_port")
        port: Mapping[str, Any] = next((p for p in sink.get("ports") or [] if p.get("name") == active), {})
        props = sink.get("properties") or {}
        return Output(name, port.get("type"), props.get("device.form_factor"), props.get("device.name"))
    return None


def mic_from_pactl(sources: Sequence[Mapping[str, Any]], name: str) -> Mic | None:
    """`name` from `pactl -f json list sources` output; None if there is no such source."""
    return next((Mic(name, (s.get("properties") or {}).get("device.name")) for s in sources if s.get("name") == name), None)


def _loudness(output: Output) -> tuple[bool | None, str]:
    """True if heard out loud, False if private, None if PipeWire doesn't say; with the evidence."""
    if output.port_type in _PRIVATE_PORTS:
        return False, f"plays on port type {output.port_type}"
    if output.port_type in _LOUD_PORTS:
        return True, f"plays on port type {output.port_type}"
    if output.form_factor in _PRIVATE_FORMS:
        return False, f"is a {output.form_factor}"
    if output.form_factor in _LOUD_FORMS:
        return True, f"is a {output.form_factor}"
    return None, f"port type {output.port_type or 'none'}, form factor {output.form_factor or 'none'}"


def decide(mode: str, output: Output | None, mic: Mic | None) -> Decision:
    """Whether to run the canceller. `mode`: "auto", "on" or "off" (config)."""
    if mode == "on":
        return Decision(True, "set to on")
    if mode == "off":
        return Decision(False, "set to off")
    if output is None:
        return Decision(False, "auto: output device not found")
    loud, why = _loudness(output)
    if loud is None:
        return Decision(False, f"auto: can't tell whether {output.name} is speakers or headphones ({why}); "
                               "set echo_cancellation to true if it is speakers")
    if not loud:
        return Decision(False, f"auto: {output.name} {why}")
    if mic is None or mic.device is None or output.device is None:
        return Decision(False, f"auto: {output.name} {why}, but can't tell whether the mic is part of the same "
                               "device; set echo_cancellation to true if the mic hears the speakers")
    if mic.device != output.device:
        return Decision(False, f"auto: {output.name} {why}, but the mic {mic.name} is a separate device")
    return Decision(True, f"auto: {output.name} {why}, and the mic {mic.name} is part of the same device")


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


def output_info(sink_name: str) -> Output | None:
    return output_from_pactl(json.loads(pactl("-f", "json", "list", "sinks")), sink_name)


def mic_info(source_name: str) -> Mic | None:
    return mic_from_pactl(json.loads(pactl("-f", "json", "list", "sources")), source_name)

"""Parakeet TDT through onnx-asr, with Silero VAD to cut long tracks into segments.

Models download once into the Hugging Face cache (~/.cache/huggingface).
They are loaded from a folder of hard links to that cache (see flatten_snapshot).
"""

import os
import subprocess
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Final

import numpy as np
import numpy.typing as npt

from trailmix import paths
from trailmix.log import log

SAMPLE_RATE: Final = 16_000  # Final: mypy reads it as Literal[16000], as onnx-asr requires
VAD_MODEL = "silero"

Wave = npt.NDArray[np.float32]
Recognizer = Callable[[Wave], list[tuple[float, float, str]]]


@dataclass(frozen=True)
class EngineSpec:
    model: str
    quantization: str | None
    providers: tuple[str, ...]


def decode(path: Path) -> Wave:
    """Any audio file -> 16 kHz mono float32, through ffmpeg."""
    proc = subprocess.run(
        ["ffmpeg", "-hide_banner", "-nostdin", "-loglevel", "error", "-i", str(path),
         "-ac", "1", "-ar", str(SAMPLE_RATE), "-f", "f32le", "-"],
        capture_output=True,
        check=False,  # returncode handled below, with ffmpeg's message
    )
    if proc.returncode != 0:
        raise RuntimeError(f"can't decode {path.name}: {proc.stderr.decode(errors='replace').strip()[-300:]}")
    return np.frombuffer(proc.stdout, dtype=np.float32)


def load(spec: EngineSpec) -> Recognizer:
    """Load model + VAD (downloading on first use). Slow: call once and reuse."""
    import onnx_asr  # heavy import, kept out of CLI startup
    from onnx_asr.loader import create_asr_resolver

    files = create_asr_resolver(spec.model).resolve_model(quantization=spec.quantization)  # downloads if needed
    snapshot = next(iter(files.values())).parent
    try:
        model_dir = flatten_snapshot(snapshot, paths.model_cache_dir() / spec.model / snapshot.name)
    except OSError as e:  # e.g. cache on another filesystem: no hard links
        log.warning("can't link %s into one folder (%s); loading it from the Hugging Face cache", spec.model, e)
        model_dir = snapshot
    asr = onnx_asr.load_model(spec.model, model_dir, quantization=spec.quantization, providers=list(spec.providers))
    vad = onnx_asr.load_vad(VAD_MODEL, providers=list(spec.providers))
    with_vad = asr.with_vad(vad)

    def recognize(wave: Wave) -> list[tuple[float, float, str]]:
        if wave.size == 0:
            return []
        return [(r.start, r.end, r.text) for r in with_vad.recognize(wave, sample_rate=SAMPLE_RATE)]

    return recognize


def flatten_snapshot(snapshot: Path, dest: Path) -> Path:
    """Hard-link every file of a Hugging Face snapshot into `dest`; return `dest`.

    huggingface_hub 2.x stores a snapshot as symlinks into separate blob
    folders, so a model and its external-data file (`encoder-model.onnx.data`)
    resolve to different directories. onnxruntime < 1.32 rejects that as data
    escaping the model directory. Hard links put both in one real folder
    without a second copy; links already pointing at the right blob are kept.
    """
    dest.mkdir(parents=True, exist_ok=True)
    wanted = {f.name: f.resolve() for f in snapshot.iterdir() if f.is_file()}
    for old in dest.iterdir():
        if old.name not in wanted:
            old.unlink()
    for name, blob in wanted.items():
        link = dest / name
        if link.exists() and link.samefile(blob):
            continue
        link.unlink(missing_ok=True)
        os.link(blob, link)
    return dest


def is_cached(model: str, quantization: str | None = None) -> bool:
    """True when the model and VAD files the loader needs are on disk (no network).

    Asks onnx-asr's own resolver in offline mode, so it checks exactly the
    file subset the loader downloads, not the whole Hugging Face repo.
    """
    from onnx_asr.loader import create_asr_resolver, create_vad_resolver

    try:
        create_asr_resolver(model, offline=True).resolve_model(quantization=quantization)
        create_vad_resolver(VAD_MODEL, offline=True).resolve_model()
    except (FileNotFoundError, OSError):
        return False
    return True

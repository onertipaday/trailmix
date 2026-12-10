"""flatten_snapshot: one folder of hard links for a Hugging Face snapshot whose
symlinks point into different blob folders (huggingface_hub 2.x layout)."""

import os

from trailmix import engine


def _snapshot(tmp_path, contents):
    """A snapshot dir of symlinks, each into its own blobs/<xx>/ shard."""
    snap = tmp_path / "hub" / "snapshots" / "abc123"
    snap.mkdir(parents=True)
    for name, data in contents.items():
        shard = tmp_path / "hub" / "blobs" / name[:2]
        shard.mkdir(parents=True, exist_ok=True)
        blob = shard / f"{name}.blob"
        blob.write_bytes(data)
        (snap / name).symlink_to(os.path.relpath(blob, snap))
    return snap


def test_flatten_links_every_file_into_one_folder(tmp_path):
    snap = _snapshot(tmp_path, {"encoder-model.onnx": b"graph", "encoder-model.onnx.data": b"weights"})
    out = engine.flatten_snapshot(snap, tmp_path / "flat")
    assert sorted(p.name for p in out.iterdir()) == ["encoder-model.onnx", "encoder-model.onnx.data"]
    for p in out.iterdir():
        assert not p.is_symlink()
        assert p.samefile((snap / p.name).resolve())  # a hard link: no second copy


def test_flatten_is_idempotent_and_follows_a_changed_blob(tmp_path):
    snap = _snapshot(tmp_path, {"vocab.txt": b"old"})
    dest = tmp_path / "flat"
    engine.flatten_snapshot(snap, dest)
    engine.flatten_snapshot(snap, dest)  # second run: nothing to redo, no error
    assert (dest / "vocab.txt").read_bytes() == b"old"

    new_blob = tmp_path / "hub" / "blobs" / "vo" / "new.blob"
    new_blob.write_bytes(b"new")
    (snap / "vocab.txt").unlink()
    (snap / "vocab.txt").symlink_to(new_blob)
    engine.flatten_snapshot(snap, dest)
    assert (dest / "vocab.txt").read_bytes() == b"new"


def test_flatten_drops_files_no_longer_in_the_snapshot(tmp_path):
    snap = _snapshot(tmp_path, {"a.onnx": b"a", "b.onnx": b"b"})
    dest = tmp_path / "flat"
    engine.flatten_snapshot(snap, dest)
    (snap / "b.onnx").unlink()
    engine.flatten_snapshot(snap, dest)
    assert [p.name for p in dest.iterdir()] == ["a.onnx"]

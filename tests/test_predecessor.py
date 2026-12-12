import hashlib
import json
import os
from pathlib import Path
import shutil
from uuid import uuid4

import pytest

from shiyi_desktop_pet import _predecessor as protection


def _prepare(tmp_path, old, new):
    return protection.prepare_predecessor(old, new, uuid4().hex, vault=tmp_path / "vault")


def test_v01_receipt_and_empty_directories_are_part_of_preserved_content(tmp_path):
    old, new = tmp_path / "original", tmp_path / "candidate"
    (old / "empty").mkdir(parents=True)
    (old / "asset").write_bytes(b"mine")
    shutil.copytree(old, new)
    assert _prepare(tmp_path, old, new)["backup"] is None
    assert not (tmp_path / "vault").exists()
    receipt = b'{"sha256": "legacy"}'
    (old / ".pack-receipt.json").write_bytes(receipt)
    proof = _prepare(tmp_path, old, new)
    location = Path(proof["backup"])
    manifest = json.loads((location / "manifest.json").read_text(encoding="utf-8"))
    assert manifest["verified"] and manifest["original"] == str(old)
    assert manifest["inventory"][".pack-receipt.json"] == hashlib.sha256(receipt).hexdigest()
    assert (location / "original" / "empty").is_dir()
    (old / "asset").write_bytes(b"edit")
    with pytest.raises(OSError):
        protection.verify_predecessor(old, proof)
    assert (location / "original" / "asset").read_bytes() == b"mine"


@pytest.mark.parametrize("fault", ["corrupt", "short_space", "copy_error"])
def test_v02_reject_unverified_preservation(tmp_path, monkeypatch, fault):
    old, new = tmp_path / "original", tmp_path / "candidate"
    old.write_bytes(b"mine")
    new.write_bytes(b"next")

    def copy(source, destination, *args, **kwargs):
        if fault == "copy_error":
            raise OSError("disk fault")
        destination.write(b"oops")

    if fault == "short_space":
        usage = shutil.disk_usage(tmp_path)._replace(free=0)
        monkeypatch.setattr(shutil, "disk_usage", lambda _: usage)
    else:
        monkeypatch.setattr(shutil, "copyfileobj", copy)
    with pytest.raises(OSError):
        _prepare(tmp_path, old, new)
    assert old.read_bytes() == b"mine"
    assert not list((tmp_path / "vault").rglob("manifest.json"))


def test_v03_partial_retirement_rechecks_remaining_bytes_and_vault(tmp_path):
    old, new = tmp_path / "original", tmp_path / "candidate"
    old.mkdir()
    new.mkdir()
    (old / "asset").write_bytes(b"mine")
    (old / "extra").write_bytes(b"keep")
    proof = _prepare(tmp_path, old, new)
    (old / "asset").unlink()
    protection.verify_predecessor(old, proof, allow_partial=True)
    (old / "late").write_bytes(b"more")
    with pytest.raises(OSError):
        protection.verify_predecessor(old, proof, allow_partial=True)
    (old / "late").unlink()
    (Path(proof["backup"]) / "original" / "asset").write_bytes(b"lost")
    with pytest.raises(OSError):
        protection.verify_predecessor(old, proof, allow_partial=True)


@pytest.mark.skipif(os.name != "nt", reason="Windows named streams")
def test_v03_directory_stream_added_when_last_listing_finishes_is_retained(tmp_path, monkeypatch):
    old, new = tmp_path / "previous", tmp_path / "current"
    old.mkdir()
    new.mkdir()
    proof = _prepare(tmp_path, old, new)
    entries = protection.verify_predecessor(old, proof, successor=new)
    iterdir = Path.iterdir
    stream = Path(f"{old}:notes")

    def add_stream(path):
        yield from iterdir(path)
        if path == old:
            stream.write_bytes(b"late private data")

    monkeypatch.setattr(Path, "iterdir", add_stream)
    with pytest.raises(OSError):
        protection.retire_predecessor(old, proof, successor=new, entries=entries)
    assert old.is_dir() and stream.read_bytes() == b"late private data"

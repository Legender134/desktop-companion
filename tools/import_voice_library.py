"""Import ear-QA-approved clean WAVs from the local voice library."""

from __future__ import annotations

import argparse
from contextlib import contextmanager
import hashlib
from io import BytesIO
import json
import math
import os
from pathlib import Path, PurePosixPath
import secrets
import shutil
import sys
import wave


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from shiyi_desktop_pet._pet_manifest import _load_manifest
from shiyi_desktop_pet._pet_pack_files import _MAX_AUDIO_BYTES, _read_manifest
from shiyi_desktop_pet.voice_pack import VOICE_MANIFEST_NAME, load_voice_pack, voice_clip_filename


CATALOG = ROOT / "work/voice-collection/library/voice_catalog.json"
SOURCE_PETS = ROOT / "src/shiyi_desktop_pet/resources/pets"
PET_IDS = ("nangongwan", "songyu", "ziling")
APPROVED_STATUSES = ("passed_round1", "passed_round2")


def _read_clean_wav(library: Path, record: dict) -> bytes:
    raw_path = record.get("clean_path")
    if not isinstance(raw_path, str) or not raw_path or "\\" in raw_path or ":" in raw_path:
        raise ValueError("clean_path must be relative to the voice library")
    relative = PurePosixPath(raw_path)
    if relative.is_absolute() or ".." in relative.parts or relative.suffix != ".wav":
        raise ValueError(f"Unsafe clean WAV path: {raw_path}")
    source = library
    for part in relative.parts:
        source /= part
        if source.is_symlink() or source.is_junction():
            raise ValueError(f"Clean WAV path cannot contain a link: {raw_path}")
    if not source.is_file():
        raise ValueError(f"Missing clean WAV: {raw_path}")
    with source.open("rb") as stream:
        payload = stream.read(_MAX_AUDIO_BYTES + 1)
    if not 1 <= len(payload) <= _MAX_AUDIO_BYTES:
        raise ValueError(f"Clean WAV must be 1 byte through 8 MiB: {raw_path}")

    qa = record.get("qa")
    clean = qa.get("clean") if isinstance(qa, dict) else None
    expected = clean.get("sha256") if isinstance(clean, dict) else None
    if not isinstance(expected, str) or hashlib.sha256(payload).hexdigest() != expected.lower():
        raise ValueError(f"SHA-256 mismatch for {raw_path}")
    return payload


def _clip_entry(record: dict, payload: bytes) -> dict:
    clip_id = record.get("clip_id")
    try:
        with wave.open(BytesIO(payload), "rb") as audio:
            duration = round(1000 * audio.getnframes() / audio.getframerate())
    except (EOFError, wave.Error) as error:
        raise ValueError(f"Cannot read clean PCM WAV for {clip_id}") from error
    entry = {
        "id": clip_id,
        "file": voice_clip_filename(clip_id),
        "text": record.get("text"),
        "category": record.get("category"),
        "durationMs": duration,
    }
    source_start = record.get("source_start_s")
    start = record.get("speech_start_s")
    end = record.get("speech_end_s")
    if any(value is not None for value in (start, end)):
        if not all(type(value) in (int, float) and math.isfinite(value) for value in (source_start, start, end)):
            raise ValueError(f"Invalid source or speech timing for {clip_id}")
        entry["speechStartMs"] = max(0, round((start - source_start) * 1000))
        entry["speechEndMs"] = min(duration, round((end - source_start) * 1000))
    suggested = record.get("suggested_actions", [])
    if not isinstance(suggested, list):
        raise ValueError(f"suggested_actions must be a list for {clip_id}")
    triggers = []
    if suggested:
        entry["actions"] = suggested
        triggers.append("interaction")
    if record.get("category") == "greeting":
        triggers.append("greeting")
    if triggers:
        entry["triggers"] = triggers
    return entry


def _same_file(source: Path, destination: Path) -> bool:
    if destination.is_symlink():
        raise ValueError(f"Import target cannot be a link: {destination}")
    if not destination.exists():
        return False
    if (
        not destination.is_file()
        or source.stat().st_size != destination.stat().st_size
        or source.read_bytes() != destination.read_bytes()
    ):
        raise FileExistsError(f"Import target already has different content: {destination}")
    return True


@contextmanager
def _inherited_staging_dir(pack_dir: Path):
    """Create a staging dir under pack_dir inheriting its directory ACLs on Windows."""
    stage = pack_dir / f".voice-import-{os.getpid()}-{secrets.token_hex(4)}"
    stage.mkdir(exist_ok=False)
    try:
        yield stage
    finally:
        shutil.rmtree(stage, ignore_errors=True)


def import_voice_library(catalog_path: Path, pack_dir: Path) -> int:
    manifest_path, manifest = _read_manifest(pack_dir)
    definition = _load_manifest(manifest, manifest_path, is_bundled=False)
    catalog = json.loads(catalog_path.read_text(encoding="utf-8"))
    if not isinstance(catalog, dict) or not isinstance(catalog.get("clips"), list):
        raise ValueError("Voice library catalog must contain a clips list")
    approved = [
        clip for clip in catalog["clips"]
        if isinstance(clip, dict) and clip.get("pet_id") == definition.pet_id
        and clip.get("ear_qa_status") in APPROVED_STATUSES
        and clip.get("include_in_library", True) is True
    ]
    if not approved:
        return 0

    library = catalog_path.parent.resolve()
    with _inherited_staging_dir(pack_dir) as stage:
        entries = []
        for record in approved:
            payload = _read_clean_wav(library, record)
            entry = _clip_entry(record, payload)
            with (stage / entry["file"]).open("xb") as stream:
                stream.write(payload)
            entries.append(entry)

        (stage / VOICE_MANIFEST_NAME).write_text(
            json.dumps({"schemaVersion": 1, "clips": entries}, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
        voice = load_voice_pack(stage, definition)
        assert voice is not None

        # Publish the manifest last so a partial copy cannot advertise missing clips.
        ordered = (*voice.files[1:], voice.manifest_path)
        missing = [file for file in ordered if not _same_file(file, pack_dir / file.name)]
        for file in missing:
            destination = pack_dir / file.name
            try:
                if os.name == "nt":
                    # Windows rename is atomic and refuses an existing target, including on exFAT.
                    file.rename(destination)
                else:
                    destination.hardlink_to(file)
            except FileExistsError:
                if not _same_file(file, destination):
                    raise
    return len(entries)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("pack_dirs", nargs="*", type=Path, help="Pet-pack directories containing pet.json")
    parser.add_argument("--catalog", type=Path, default=CATALOG)
    arguments = parser.parse_args(argv)
    for pack_dir in arguments.pack_dirs or [SOURCE_PETS / pet_id for pet_id in PET_IDS]:
        print(f"{pack_dir.name}: {import_voice_library(arguments.catalog, pack_dir)} approved clips")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

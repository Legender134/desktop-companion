"""Shared manifest and asset-file checks for data-only pet packs."""

from __future__ import annotations

import json
from pathlib import Path
import re
import stat
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .models import PetDefinition


_PERSISTED_PET_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_PACK_KEY = re.compile(r"^[a-z][A-Za-z0-9]{0,63}$")
_ACTION_KEY = re.compile(r"^[a-z][A-Za-z0-9-]{0,63}$")
_ATLAS_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.webp$")
_ACTION_AUDIO_PATH = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*\.(?:wav|ogg|mp3)$")
_MANIFEST_NAME = "pet.json"
_MAX_MANIFEST_BYTES = 1024 * 1024
_MAX_ATLASES = 512
_MAX_ROW_STRIPS = 256
_MAX_ATLAS_BYTES = 8192 * 1024 * 1024
_MAX_SINGLE_ATLAS_FILE_BYTES = 256 * 1024 * 1024
_MAX_DECODED_PIXELS = 48_000_000_000
_MAX_ATLAS_DIMENSION = 16_383
_MAX_ATLAS_PIXELS = 256_000_000
_MAX_AUDIO_BYTES = 8 * 1024 * 1024


def _check_atlas_file_size(size: int, label: str) -> None:
    if size > _MAX_ATLAS_BYTES:
        raise ValueError(f"encoded atlas files may total at most {_MAX_ATLAS_BYTES // (1024 * 1024)} MiB")
    if size > _MAX_SINGLE_ATLAS_FILE_BYTES:
        raise ValueError(f"encoded atlas {label} may be at most {_MAX_SINGLE_ATLAS_FILE_BYTES // (1024 * 1024)} MiB")


def _stat_regular_atlas_file(
    path: Path, missing_msg: str, link_msg: str, *, stamps: dict[Path, tuple[int, int]] | None = None,
) -> int:
    """Validate a regular non-symlink atlas file and return its byte size in one syscall."""
    try:
        info = path.stat(follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        raise ValueError(missing_msg) from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError(link_msg)
    if not stat.S_ISREG(info.st_mode):
        raise ValueError(missing_msg)
    _check_atlas_file_size(info.st_size, path.name)
    if stamps is not None:
        stamps[path] = info.st_size, info.st_mtime_ns
    return info.st_size


def is_valid_pet_id(value: object) -> bool:
    # Existing settings may store IDs from earlier pack formats.
    return isinstance(value, str) and _PERSISTED_PET_ID.fullmatch(value) is not None


def _declared_pack_files(definition: PetDefinition) -> tuple[Path, ...]:
    files = {definition.manifest_path, *(atlas.path for atlas in definition.atlases)}
    files.update(path for atlas in definition.atlases for path in atlas.row_strips)
    for atlas in definition.atlases:
        if atlas.video is not None:
            files.add(atlas.video.path)
            if atlas.video.hitmask_path is not None:
                files.add(atlas.video.hitmask_path)
    files.update(action.audio_path for action in definition.actions if action.audio_path is not None)
    if definition.voice_pack is not None:
        files.update(definition.voice_pack.files)
    if definition.music_pack is not None:
        files.add(definition.music_pack.manifest_path)
        files.update(definition.music_pack.all_files)
    if definition.persona is not None:
        files.add(definition.manifest_path.with_name("persona.json"))
    return tuple(sorted(files))


def _read_manifest(
    directory: Path, *, stamps: dict[Path, tuple[int, int]] | None = None,
) -> tuple[Path, dict[str, object]]:
    if directory.is_symlink() or (
        hasattr(directory, "is_junction") and directory.is_junction()
    ):
        raise ValueError("pet directory cannot be a link or junction")

    manifest_path = directory / _MANIFEST_NAME
    try:
        info = manifest_path.stat(follow_symlinks=False)
    except (FileNotFoundError, NotADirectoryError):
        raise ValueError("pet.json is missing") from None
    if stat.S_ISLNK(info.st_mode):
        raise ValueError("pet.json cannot be a link")
    if not stat.S_ISREG(info.st_mode):
        raise ValueError("pet.json is missing")
    if info.st_size > _MAX_MANIFEST_BYTES:
        raise ValueError(f"pet.json is too large (maximum {_MAX_MANIFEST_BYTES // 1024} KiB)")
    if stamps is not None:
        stamps[manifest_path] = info.st_size, info.st_mtime_ns

    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(manifest, dict):
        raise ValueError("pet.json must contain an object")
    return manifest_path, manifest


def _parse_manifest_identity(
    manifest: dict[str, object], directory: Path
) -> tuple[str, str, str]:
    pet_id = manifest.get("id")
    if not isinstance(pet_id, str) or _PACK_KEY.fullmatch(pet_id) is None:
        raise ValueError("invalid pet id")
    if directory.name != pet_id:
        raise ValueError("pet id must match its directory name")

    display_name = manifest.get("displayName")
    if not isinstance(display_name, str) or not display_name.strip():
        raise ValueError("displayName is required")
    display_name = display_name.strip()
    if len(display_name) > 80 or any(
        ord(character) < 32 or 127 <= ord(character) <= 159
        for character in display_name
    ):
        raise ValueError("displayName must be 1 through 80 characters without controls")

    description = manifest.get("description", "")
    if not isinstance(description, str) or len(description) > 500:
        raise ValueError("description must be text with at most 500 characters")
    if any(ord(character) < 32 or ord(character) == 127 for character in description):
        raise ValueError("description contains control characters")
    return pet_id, display_name, description


def _parse_action_audio(
    action_key: str,
    raw_entry: dict[str, object],
    directory: Path | None,
    *, validated: set[str] | None = None,
) -> tuple[Path | None, float, bool]:
    audio_value = raw_entry.get("audio")
    if audio_value is None:
        if "audioVolume" in raw_entry or "audioLoop" in raw_entry:
            raise ValueError(
                f"actions.{action_key} audioVolume and audioLoop require audio"
            )
        return None, 0.75, False
    if (
        not isinstance(audio_value, str)
        or _ACTION_AUDIO_PATH.fullmatch(audio_value) is None
        or Path(audio_value).name != audio_value
    ):
        raise ValueError(
            f"actions.{action_key}.audio must be a bare .wav, .ogg, or .mp3 filename"
        )
    if directory is None:
        raise ValueError(f"actions.{action_key}.audio requires a pet directory")
    audio_path = directory / audio_value
    if validated is None or audio_value not in validated:
        try:
            info = audio_path.stat(follow_symlinks=False)
        except (FileNotFoundError, NotADirectoryError):
            raise ValueError(f"actions.{action_key}.audio file is missing") from None
        if stat.S_ISLNK(info.st_mode):
            raise ValueError(f"actions.{action_key}.audio file cannot be a link")
        if not stat.S_ISREG(info.st_mode):
            raise ValueError(f"actions.{action_key}.audio file is missing")
        if not 0 < info.st_size <= _MAX_AUDIO_BYTES:
            raise ValueError(f"actions.{action_key}.audio file must be 1 byte through 8 MiB")
        if validated is not None:
            validated.add(audio_value)
    volume = raw_entry.get("audioVolume", 0.75)
    if not _is_number_between(volume, 0.0, 1.0):
        raise ValueError(
            f"actions.{action_key}.audioVolume must be a number from 0 to 1"
        )
    loop = raw_entry.get("audioLoop", False)
    if not isinstance(loop, bool):
        raise ValueError(f"actions.{action_key}.audioLoop must be boolean")
    return audio_path, float(volume), loop


def _is_int_between(value: object, lower: int, upper: int) -> bool:
    return (
        isinstance(value, int)
        and not isinstance(value, bool)
        and lower <= value <= upper
    )


def _is_number_between(value: object, lower: float, upper: float) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and lower <= value <= upper
    )

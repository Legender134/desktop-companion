"""Form-scoped and built-in background music manifests plus custom user track library."""

from __future__ import annotations

from collections.abc import Iterable
from contextlib import ExitStack
from dataclasses import dataclass
from hashlib import sha256
import json
import os
from pathlib import Path
import re
import stat
from tempfile import NamedTemporaryFile
from threading import Lock
from typing import TYPE_CHECKING

from ._pack_archive_io import contained_path, path_info
from .resource_locator import resource_root

if TYPE_CHECKING:
    from concurrent.futures import Executor, Future

    from .models import PetDefinition


MUSIC_MANIFEST_NAME = "music.json"
BUILTIN_MUSIC_CATALOG_NAME = "music_catalog.json"
GLOBAL_MUSIC_PET_ID = "global"
GLOBAL_MUSIC_FORM_ID = "builtin"
SUPPORTED_MUSIC_EXTENSIONS = frozenset({".ogg", ".wav", ".mp3", ".flac", ".m4a"})
VALID_MUSIC_CATEGORIES = frozenset({"vocal", "ost", "custom"})
MAX_CUSTOM_TRACK_BYTES = 50 * 1024 * 1024  # 50 MiB per imported track
MAX_TRACKS_PER_FORM = 128

_SAFE_KEY_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")
_SAFE_SEGMENT_RE = re.compile(r"^[A-Za-z0-9._-]{1,120}$")


@dataclass(frozen=True, slots=True)
class MusicTrackDefinition:
    id: str
    title: str
    file: Path
    artist: str = ""
    is_custom: bool = False
    category: str = "ost"
    duration_ms: int = 0


@dataclass(frozen=True, slots=True)
class FormMusicDefinition:
    form_key: str
    label: str
    tracks: tuple[MusicTrackDefinition, ...]
    autoplay: bool = True
    shuffle: bool = True
    volume: float = 0.65
    duck_volume: float = 0.25
    allow_custom_import: bool = True
    use_builtin_library: bool = False
    trigger_actions: tuple[str, ...] = ()


@dataclass(frozen=True, slots=True)
class MusicPackDefinition:
    manifest_path: Path
    forms: dict[str, FormMusicDefinition]

    def for_form(self, form_key: str) -> FormMusicDefinition | None:
        return self.forms.get(form_key)

    @property
    def all_files(self) -> tuple[Path, ...]:
        seen: dict[Path, None] = {}
        for cfg in self.forms.values():
            for track in cfg.tracks:
                seen[track.file] = None
        return tuple(seen)


def _check_safe_audio_file(
    pack_dir: Path, raw_name: object, label: str, *, resolved_dir: Path | None = None,
) -> Path:
    if not isinstance(raw_name, str) or not raw_name or "/" in raw_name or "\\" in raw_name:
        raise ValueError(f"{label} must be a single filename inside the pack directory")
    if not _SAFE_SEGMENT_RE.match(raw_name) or raw_name in {".", ".."}:
        raise ValueError(f"{label} has an unsupported filename: {raw_name!r}")
    path = pack_dir / raw_name
    if path.suffix.lower() not in SUPPORTED_MUSIC_EXTENSIONS:
        raise ValueError(f"{label} has an unsupported audio extension: {path.suffix!r}")
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{label} must reference an existing regular file: {raw_name!r}")
    if resolved_dir is None:
        resolved_dir = pack_dir.resolve()
    resolved_file = path.resolve()
    if resolved_dir not in resolved_file.parents:
        raise ValueError(f"{label} escapes pack directory: {raw_name!r}")
    return path


def _number_between(value: object, low: float, high: float, label: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"{label} must be a number")
    result = float(value)
    if not (low <= result <= high):
        raise ValueError(f"{label} must be between {low} and {high}")
    return result


def _parse_track_entry(
    base_dir: Path, item: object, label: str, seen_ids: set[str], *, resolved_dir: Path | None = None,
) -> MusicTrackDefinition:
    if not isinstance(item, dict):
        raise ValueError(f"{label} must be an object")
    bad_track = set(item) - {"id", "title", "file", "artist", "category", "durationMs"}
    if bad_track:
        raise ValueError(f"{label} unknown fields: {sorted(bad_track)}")
    tid = item.get("id")
    if not isinstance(tid, str) or not _SAFE_KEY_RE.match(tid):
        raise ValueError(f"{label}.id is invalid")
    if tid.casefold() in seen_ids:
        raise ValueError(f"duplicate music track id {tid!r}")
    seen_ids.add(tid.casefold())
    title = item.get("title")
    if not isinstance(title, str) or not title.strip():
        raise ValueError(f"{label}.title must be non-empty")
    artist = item.get("artist", "")
    if not isinstance(artist, str):
        raise ValueError(f"{label}.artist must be a string")
    category = item.get("category", "ost")
    if not isinstance(category, str) or category not in VALID_MUSIC_CATEGORIES:
        raise ValueError(f"{label}.category must be one of {sorted(VALID_MUSIC_CATEGORIES)}")
    duration_raw = item.get("durationMs", 0)
    if isinstance(duration_raw, bool) or not isinstance(duration_raw, int) or duration_raw < 0:
        raise ValueError(f"{label}.durationMs must be a non-negative integer")
    audio_path = _check_safe_audio_file(base_dir, item.get("file"), f"{label}.file", resolved_dir=resolved_dir)
    return MusicTrackDefinition(
        tid,
        title.strip(),
        audio_path,
        artist.strip(),
        is_custom=False,
        category=category,
        duration_ms=duration_raw,
    )


def load_builtin_music_library(music_dir: Path | None = None) -> tuple[MusicTrackDefinition, ...]:
    """Load the app-bundled background music catalog (`resources/music/music_catalog.json`)."""
    if music_dir is None:
        try:
            music_dir = resource_root() / "music"
        except FileNotFoundError:
            return ()
    return _load_catalog(music_dir)


def _load_catalog(music_dir: Path, resolved_dir: Path | None = None) -> tuple[MusicTrackDefinition, ...]:
    catalog_path = music_dir / BUILTIN_MUSIC_CATALOG_NAME
    if not catalog_path.is_file() or catalog_path.is_symlink():
        return ()
    try:
        if resolved_dir is None:
            resolved_dir = music_dir.resolve()
        raw = json.loads(catalog_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError):
        return ()
    if not isinstance(raw, dict) or raw.get("schemaVersion") != 1:
        return ()
    raw_tracks = raw.get("tracks")
    if not isinstance(raw_tracks, list):
        return ()
    tracks: list[MusicTrackDefinition] = []
    seen_ids: set[str] = set()
    for idx, item in enumerate(raw_tracks):
        try:
            tracks.append(_parse_track_entry(
                music_dir, item, f"music_catalog.tracks[{idx}]", seen_ids, resolved_dir=resolved_dir,
            ))
        except ValueError:
            continue
    return tuple(tracks)


def load_installed_music_packs(
    music_packs_root: Path | None, *, excluded_directories: frozenset[Path] = frozenset(),
) -> tuple[MusicTrackDefinition, ...]:
    """Load tracks from all installed modular music packs under ``<root>/music-packs/*/``."""
    if music_packs_root is None:
        return ()
    if any(music_packs_root.absolute().is_relative_to(root) for root in excluded_directories):
        return ()
    try:
        if not music_packs_root.is_dir() or music_packs_root.is_symlink():
            return ()
        pack_dirs = sorted(music_packs_root.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return ()
    tracks: list[MusicTrackDefinition] = []
    seen_ids: set[str] = set()
    for pack_dir in pack_dirs:
        if pack_dir.name.startswith("."):
            continue
        try:
            if not pack_dir.is_dir() or pack_dir.is_symlink():
                continue
            resolved = None
            if excluded_directories:
                absolute = pack_dir.absolute()
                if any(absolute.is_relative_to(root) for root in excluded_directories):
                    continue
                resolved = pack_dir.resolve()
                if any(resolved.is_relative_to(root) for root in excluded_directories):
                    continue
        except OSError:
            continue
        for item in _load_catalog(pack_dir, resolved):
            key = item.id.casefold()
            if key not in seen_ids:
                seen_ids.add(key)
                tracks.append(item)
    return tuple(tracks)


def load_available_music_library(
    music_packs_root: Path | None = None,
    builtin_dir: Path | None = None,
    *,
    include_bundled_fallback: bool = True,
    excluded_directories: frozenset[Path] = frozenset(),
) -> tuple[MusicTrackDefinition, ...]:
    """Worker-safe catalog snapshot. Pass the result to set_builtin_tracks on the GUI thread."""
    excluded_directories = frozenset(excluded_directories)
    tracks: list[MusicTrackDefinition] = list(load_installed_music_packs(
        music_packs_root, excluded_directories=excluded_directories,
    ))
    seen_ids = {t.id.casefold() for t in tracks}
    if include_bundled_fallback or builtin_dir is not None:
        for item in load_builtin_music_library(builtin_dir):
            key = item.id.casefold()
            if key not in seen_ids:
                seen_ids.add(key)
                tracks.append(item)
    return tuple(tracks)


def load_available_music_library_async(
    executor: Executor,
    music_packs_root: Path | None = None,
    builtin_dir: Path | None = None,
    *,
    include_bundled_fallback: bool = True,
    excluded_directories: Iterable[Path] = (),
) -> Future[tuple[MusicTrackDefinition, ...]]:
    """Freeze GUI-owned exclusions before submitting to the caller's worker."""
    return executor.submit(
        load_available_music_library, music_packs_root, builtin_dir,
        include_bundled_fallback=include_bundled_fallback, excluded_directories=frozenset(excluded_directories),
    )


def load_music_pack(pack_dir: Path, pet_definition: PetDefinition) -> MusicPackDefinition | None:
    """Load optional `music.json` sidecar for form-scoped repertoire playback."""
    manifest_path = pack_dir / MUSIC_MANIFEST_NAME
    if not manifest_path.exists():
        return None
    if manifest_path.is_symlink() or not manifest_path.is_file():
        raise ValueError("music.json must be a regular file")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    except (OSError, ValueError, RecursionError) as error:
        raise ValueError(f"invalid music.json: {error}") from error
    if not isinstance(raw, dict):
        raise ValueError("music.json root must be an object")
    unknown = set(raw) - {"schemaVersion", "forms"}
    if unknown:
        raise ValueError(f"music.json contains unknown fields: {sorted(unknown)}")
    if raw.get("schemaVersion") != 1:
        raise ValueError("music.json schemaVersion must be 1")

    valid_forms = {form.key for form in pet_definition.forms}
    valid_actions = {str(action.action_id) for action in pet_definition.actions}
    raw_forms = raw.get("forms")
    if not isinstance(raw_forms, dict) or not raw_forms:
        raise ValueError("music.json.forms must be a non-empty object")

    resolved_dir = pack_dir.resolve()
    parsed_forms: dict[str, FormMusicDefinition] = {}
    for form_key, entry in raw_forms.items():
        if form_key not in valid_forms:
            raise ValueError(f"music.json.forms.{form_key} references unknown form")
        if not isinstance(entry, dict):
            raise ValueError(f"music.json.forms.{form_key} must be an object")
        bad_keys = set(entry) - {
            "label",
            "autoplay",
            "shuffle",
            "volume",
            "duckVolume",
            "allowCustomImport",
            "useBuiltinLibrary",
            "triggerActions",
            "tracks",
        }
        if bad_keys:
            raise ValueError(f"music.json.forms.{form_key} has unknown fields: {sorted(bad_keys)}")
        label = entry.get("label", "形态曲库")
        if not isinstance(label, str) or not label.strip():
            raise ValueError(f"music.json.forms.{form_key}.label must be a non-empty string")
        autoplay = entry.get("autoplay", True)
        shuffle = entry.get("shuffle", True)
        allow_custom = entry.get("allowCustomImport", True)
        use_builtin = entry.get("useBuiltinLibrary", False)
        if not all(isinstance(v, bool) for v in (autoplay, shuffle, allow_custom, use_builtin)):
            raise ValueError(f"music.json.forms.{form_key} boolean flags must be booleans")
        volume = _number_between(entry.get("volume", 0.65), 0.0, 1.0, f"music.json.forms.{form_key}.volume")
        duck = _number_between(entry.get("duckVolume", 0.25), 0.0, 1.0, f"music.json.forms.{form_key}.duckVolume")

        raw_triggers = entry.get("triggerActions", [])
        if not isinstance(raw_triggers, list):
            raise ValueError(f"music.json.forms.{form_key}.triggerActions must be a list")
        trigger_actions: list[str] = []
        for idx, act_key in enumerate(raw_triggers):
            if not isinstance(act_key, str) or act_key not in valid_actions:
                raise ValueError(
                    f"music.json.forms.{form_key}.triggerActions[{idx}] references unknown action: {act_key!r}"
                )
            if act_key not in trigger_actions:
                trigger_actions.append(act_key)

        raw_tracks = entry.get("tracks", [])
        if not isinstance(raw_tracks, list) or len(raw_tracks) > MAX_TRACKS_PER_FORM:
            raise ValueError(f"music.json.forms.{form_key}.tracks must be a list of <= {MAX_TRACKS_PER_FORM} tracks")
        tracks: list[MusicTrackDefinition] = []
        seen_ids: set[str] = set()
        for idx, item in enumerate(raw_tracks):
            tracks.append(
                _parse_track_entry(
                    pack_dir, item, f"music.json.forms.{form_key}.tracks[{idx}]", seen_ids,
                    resolved_dir=resolved_dir,
                )
            )

        parsed_forms[form_key] = FormMusicDefinition(
            form_key=form_key,
            label=label.strip(),
            tracks=tuple(tracks),
            autoplay=autoplay,
            shuffle=shuffle,
            volume=volume,
            duck_volume=duck,
            allow_custom_import=allow_custom,
            use_builtin_library=use_builtin,
            trigger_actions=tuple(trigger_actions),
        )
    return MusicPackDefinition(manifest_path=manifest_path, forms=parsed_forms)


class UserMusicLibrary:
    """Persist user-imported custom tracks per (pet_id, form_id) under user data dir."""

    def __init__(self, base_dir: Path) -> None:
        self.base_dir = base_dir
        self._index_lock = Lock()

    def _slot_dir(self, pet_id: str, form_id: str) -> Path:
        if not _SAFE_KEY_RE.match(pet_id) or not _SAFE_KEY_RE.match(form_id):
            raise ValueError(f"invalid music library slot: {pet_id!r}/{form_id!r}")
        return self.base_dir / pet_id / form_id

    def _index_path(self, pet_id: str, form_id: str) -> Path:
        return self._slot_dir(pet_id, form_id) / "library.json"

    def _read_index(self, pet_id: str, form_id: str, *, strict: bool = False) -> list[dict[str, str]]:
        path = self._index_path(pet_id, form_id)
        try:
            if path.is_symlink():
                raise ValueError("无效的音乐库索引")
            if not strict and not path.is_file():
                return []
            data = json.loads(path.read_text(encoding="utf-8"))
            if not isinstance(data, dict) or not isinstance(data.get("tracks"), list):
                raise ValueError("无效的音乐库索引")
        except FileNotFoundError:
            return []
        except (OSError, ValueError):
            if strict:
                raise
            return []
        entries: list[dict[str, str]] = []
        for item in data["tracks"]:
            if isinstance(item, dict) and all(isinstance(item.get(k), str) for k in ("id", "title", "file")):
                entries.append({
                    "id": item["id"],
                    "title": item["title"],
                    "file": item["file"],
                    "artist": str(item.get("artist", "用户导入")),
                })
            elif strict:
                raise ValueError("无效的音乐库索引")
        return entries

    def _write_index(self, pet_id: str, form_id: str, entries: list[dict[str, str]]) -> None:
        slot = self._slot_dir(pet_id, form_id)
        slot.mkdir(parents=True, exist_ok=True)
        index_path = slot / "library.json"
        payload = json.dumps({"schemaVersion": 1, "tracks": entries}, ensure_ascii=False, indent=2) + "\n"
        with NamedTemporaryFile("w", encoding="utf-8", dir=slot, delete_on_close=False, suffix=".tmp") as tmp:
            tmp.write(payload)
            tmp.close()
            Path(tmp.name).replace(index_path)

    def list_tracks(self, pet_id: str, form_id: str) -> tuple[MusicTrackDefinition, ...]:
        slot = self._slot_dir(pet_id, form_id)
        tracks: list[MusicTrackDefinition] = []
        for item in self._read_index(pet_id, form_id):
            fname = item["file"]
            if "/" in fname or "\\" in fname or not _SAFE_SEGMENT_RE.match(fname):
                continue
            audio_path = slot / fname
            if audio_path.is_file() and not audio_path.is_symlink():
                tracks.append(
                    MusicTrackDefinition(
                        id=item["id"],
                        title=item["title"],
                        file=audio_path,
                        artist=item.get("artist", "用户导入"),
                        is_custom=True,
                        category="custom",
                    )
                )
        return tuple(tracks)

    def import_files(
        self, pet_id: str, form_id: str, source_paths: Iterable[Path]
    ) -> list[MusicTrackDefinition]:
        slot = self._slot_dir(pet_id, form_id)
        sources = []
        for raw_src in source_paths:
            src = Path(raw_src)
            if not src.is_file():
                raise ValueError(f"音频文件不可用：{src.name}")
            if src.suffix.lower() not in SUPPORTED_MUSIC_EXTENSIONS:
                raise ValueError(f"不支持的音频格式：{src.suffix}（仅支持 mp3/wav/ogg/flac/m4a）")
            size = src.stat().st_size
            if not 0 < size <= MAX_CUSTOM_TRACK_BYTES:
                raise ValueError(f"音频文件大小超限（需 1B–50MiB）：{src.name}")
            if len(sources) >= MAX_TRACKS_PER_FORM:
                raise ValueError(f"单次最多导入 {MAX_TRACKS_PER_FORM} 首自定义曲目")
            sources.append((src, size))
        if not sources:
            return []

        contained_path(self.base_dir, pet_id, form_id, "library.json")
        slot.mkdir(parents=True, exist_ok=True)
        staged = []
        with ExitStack() as temps:
            for src, size in sources:
                tmp = temps.enter_context(NamedTemporaryFile(dir=slot, suffix=".tmp", delete_on_close=False))
                digest = sha256()
                copied = 0
                with src.open("rb") as stream:
                    while chunk := stream.read(256 * 1024):
                        copied += len(chunk)
                        if copied > size:
                            raise ValueError(f"音频文件大小已改变：{src.name}")
                        tmp.write(chunk)
                        digest.update(chunk)
                if copied != size:
                    raise ValueError(f"音频文件大小已改变：{src.name}")
                tmp.close()
                staged.append((src, Path(tmp.name), digest.hexdigest()[:12]))

            # Only the short read-modify-publish step contends with a removal.
            with self._index_lock, ExitStack() as rollback:
                entries = self._read_index(pet_id, form_id, strict=True)
                by_id = {entry["id"]: entry for entry in entries}
                imported = []
                for src, temporary, digest in staged:
                    track_id = f"custom_{digest}"
                    title = src.stem.strip() or f"自定义曲目 {digest[:6]}"
                    entry = by_id.get(track_id)
                    indexed = entry is not None
                    if entry is None:
                        if len(entries) >= MAX_TRACKS_PER_FORM:
                            raise ValueError(f"单个形态最多导入 {MAX_TRACKS_PER_FORM} 首自定义曲目")
                        filename = track_id + src.suffix.lower()
                        entry = {"id": track_id, "title": title, "file": filename, "artist": "用户导入"}
                        entries.append(entry)
                        by_id[track_id] = entry
                    filename = entry["file"]
                    if (Path(filename).suffix not in SUPPORTED_MUSIC_EXTENSIONS
                            or filename != track_id + Path(filename).suffix):
                        raise ValueError("无效的音频文件名")
                    dst = slot / filename
                    existing = path_info(dst)
                    if existing is None:
                        # Atomic no-clobber publication, including across competing creators.
                        original = temporary.stat()
                        if os.name == "nt":
                            temporary.rename(dst)
                        else:
                            os.link(temporary, dst)
                        rollback.callback(self._rollback_track, dst, original)
                    elif not indexed or not stat.S_ISREG(existing.st_mode):
                        raise ValueError("无效的音频文件")
                    imported.append(MusicTrackDefinition(
                        track_id, entry["title"], dst, entry["artist"], is_custom=True, category="custom",
                    ))
                temps.close()
                self._write_index(pet_id, form_id, entries)
                rollback.pop_all()
                return imported

    @staticmethod
    def _rollback_track(path: Path, original: os.stat_result) -> None:
        current = path_info(path)
        if current is not None and os.path.samestat(original, current):
            path.unlink()

    def remove_track(self, pet_id: str, form_id: str, track_id: str) -> bool:
        with self._index_lock:
            return self._remove_track(pet_id, form_id, track_id)

    def _remove_track(self, pet_id: str, form_id: str, track_id: str) -> bool:
        try:
            contained_path(self.base_dir, pet_id, form_id, "library.json")
            entries = self._read_index(pet_id, form_id)
        except (OSError, ValueError):
            return False
        for idx, item in enumerate(entries):
            if item["id"] == track_id:
                filename = item["file"]
                break
        else:
            return False
        if not _SAFE_SEGMENT_RE.fullmatch(filename) or Path(filename).suffix.lower() not in SUPPORTED_MUSIC_EXTENSIONS:
            return False
        try:
            removed_file = contained_path(self.base_dir, pet_id, form_id, filename)
            original = path_info(removed_file)
            if original is not None and not stat.S_ISREG(original.st_mode):
                return False
            contained_path(self.base_dir, pet_id, form_id, "library.json")
        except (OSError, ValueError):
            return False

        self._write_index(pet_id, form_id, entries[:idx] + entries[idx + 1:])
        try:
            removed_file = contained_path(self.base_dir, pet_id, form_id, filename)
            current = path_info(removed_file)
            if original is not None and current is not None and os.path.samestat(original, current):
                removed_file.unlink()
        except (OSError, ValueError):
            pass
        return True

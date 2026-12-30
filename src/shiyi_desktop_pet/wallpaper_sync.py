"""Follow the selected pet's committed form with a recoverable desktop transaction."""

from __future__ import annotations

from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
import hashlib
import json
import logging
import os
from pathlib import Path
import re
import stat
import tempfile
from threading import Condition, Event, Thread
from time import monotonic, sleep

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QObject, Qt, QTimer, Signal, Slot
from PySide6.QtGui import QImageReader

from . import _wallpaper_engine
from ._migration_retirement import file_identity
from ._pack_archive_io import durable_pack_replace
from .wallpaper_service import (
    VerifiedWallpaper, WallpaperDownloadController, configure_wallpaper_reader,
    image_was_decoded, remember_decoded_image,
)
from .windows_wallpaper import (
    DesktopWallpaperBackend, WallpaperChangedError, WallpaperSnapshot, WallpaperUnsupportedError,
    WindowsDesktopWallpaperBackend, desktop_wallpaper_apartment, wait_for_wallpaper_worker,
)

_LOGGER = logging.getLogger(__name__)
_MAX_IMAGE_BYTES = 64 * 1024 * 1024
_MAX_IMAGE_PIXELS = 64 * 1024 * 1024
_MAX_JOURNAL_BYTES = 1024 * 1024
_JOURNAL_NAME = "journal.json"
_RESTORE_PENDING_NAME = "restore-pending"
_RECLAIM_PREFIX = ".reclaim-"
_JOURNAL_REPLACE_DELAYS = (0.01, 0.02, 0.04, 0.08)
_DEBOUNCE_MS = 400
_RETRY_SECONDS = (30, 120, 600)
_EXTENSIONS = {b"png": "png", b"jpeg": "jpg", b"bmp": "bmp", b"webp": "webp"}
_SHA256 = re.compile(r"[0-9a-f]{64}")
_MANAGED_COPY = re.compile(r"(original|applied)-([0-9a-f]{64})\.(png|jpg|bmp|webp)")

OfficialWallpaperRequest = Callable[
    [str, str | None, Callable[[VerifiedWallpaper | None], None]], Callable[[], None] | None,
]
UserWallpaperLookup = Callable[[str, str | None], Path | None]
ContextCheck = Callable[[str, str, str | None, int], bool]


def default_sync_root() -> Path:
    local = os.environ.get("LOCALAPPDATA")
    base = Path(local) if local else Path.home() / "AppData" / "Local"
    return base / "DesktopCompanion" / "wallpaper-sync"


@dataclass(frozen=True, slots=True)
class _Picture:
    data: bytes
    extension: str
    sha256: str


def _read_bounded(path: Path) -> bytes:
    if not stat.S_ISREG(path.stat().st_mode):
        raise OSError("Wallpaper file is unavailable")
    with path.open("rb") as stream:
        data = stream.read(_MAX_IMAGE_BYTES + 1)
    if not data or len(data) > _MAX_IMAGE_BYTES:
        raise ValueError("Wallpaper size is out of bounds")
    return data


def _read_picture(path: Path, *, for_application: bool = False, expected_sha256: str | None = None) -> _Picture:
    content = _read_bounded(path)
    digest = hashlib.sha256(content).hexdigest()
    if expected_sha256 is not None and digest != expected_sha256:
        raise ValueError("Official wallpaper does not match its catalog digest")
    source = QBuffer()
    source.setData(QByteArray(content))
    source.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(source)
    kind = configure_wallpaper_reader(reader, content[:12])
    if kind is None:
        raise ValueError("Wallpaper is not a supported image")
    extension = _EXTENSIONS[kind]
    size = reader.size()
    if not size.isValid() or min(size.width(), size.height()) < 1:
        raise ValueError("Wallpaper is not a supported image")
    if max(size.width(), size.height()) > 16384 or size.width() * size.height() > _MAX_IMAGE_PIXELS:
        raise ValueError("Wallpaper dimensions are out of bounds")
    if reader.imageCount() > 1:
        raise ValueError("Animated wallpapers are unsupported")
    convert = for_application and extension == "webp"
    if not convert and image_was_decoded(digest):
        return _Picture(content, extension, digest)
    image = reader.read()
    if image.isNull() or image.size() != size:
        raise ValueError("Wallpaper could not be decoded")
    remember_decoded_image(digest)
    if convert:
        # Windows does not consistently accept WebP through SPI. Preserve the pixels in PNG.
        output = QBuffer()
        output.open(QIODevice.OpenModeFlag.WriteOnly)
        if not image.save(output, "PNG") or output.size() > _MAX_IMAGE_BYTES:
            raise ValueError("Wallpaper could not be converted to PNG")
        content = bytes(output.data())
        return _Picture(content, "png", hashlib.sha256(content).hexdigest())
    return _Picture(content, extension, digest)


def validate_local_wallpaper(path: Path) -> None:
    """Preflight a binding without copying it or accessing the desktop."""
    _read_picture(path, for_application=True)


def _atomic_write(target: Path, data: bytes) -> None:
    target.parent.mkdir(parents=True, exist_ok=True)
    temporary: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(dir=target.parent, prefix=".wallpaper-", delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        delays = _JOURNAL_REPLACE_DELAYS if target.name == _JOURNAL_NAME else ()
        publish = durable_pack_replace if target.name == _RESTORE_PENDING_NAME else os.replace
        for delay in (*delays, None):
            try:
                publish(temporary, target)
            except OSError as error:
                # MoveFileEx can report access denied when a Windows reader
                # opened the destination without FILE_SHARE_DELETE.
                if delay is None or getattr(error, "winerror", None) not in {5, 32, 33}:
                    raise
                sleep(delay)
            else:
                break
        temporary = None
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


@dataclass(frozen=True, slots=True)
class _Copy:
    filename: str
    sha256: str

    @classmethod
    def load(cls, value: dict, role: str) -> _Copy:
        filename, sha = value["filename"], value["sha256"]
        if not isinstance(sha, str) or not _SHA256.fullmatch(sha):
            raise ValueError("Invalid wallpaper digest")
        if filename not in {f"{role}-{sha}.{extension}" for extension in _EXTENSIONS.values()}:
            raise ValueError("Invalid wallpaper backup filename")
        return cls(filename, sha)


@dataclass(frozen=True, slots=True)
class _Original:
    snapshot: WallpaperSnapshot
    backup: _Copy
    engine: _wallpaper_engine.EngineSession | None = None

    @classmethod
    def load(cls, value: dict) -> _Original:
        data = value["snapshot"]
        paths = tuple(Path(data[name]) if data[name] else None for name in ("path", "registry_path", "spi_path"))
        path, registry_path, spi_path = paths
        style, tile = data["style"], data["tile"]
        if path is None or any(item is not None and not item.is_absolute() for item in paths):
            raise ValueError("Invalid wallpaper snapshot path")
        if not isinstance(style, str) or not isinstance(tile, str):
            raise ValueError("Invalid wallpaper snapshot layout")
        session = value.get("engine")
        return cls(
            WallpaperSnapshot(path, style, tile, registry_path, spi_path), _Copy.load(value["backup"], "original"),
            _wallpaper_engine.EngineSession.load(session) if session is not None else None,
        )


@dataclass(frozen=True, slots=True)
class _Journal:
    state: str = "idle"
    original: _Original | None = None
    pending_apply: _Copy | None = None
    last_applied: _Copy | None = None
    manual_previous_state: str | None = None


class _ManualWallpaperChange(RuntimeError):
    pass


@dataclass(frozen=True, slots=True)
class _Observation:
    snapshot: WallpaperSnapshot
    sha256: str | None


class _DesktopTransaction:
    def __init__(self, root: Path, backend: DesktopWallpaperBackend) -> None:
        self.root = Path(os.path.abspath(root))
        self.journal_path = self.root / _JOURNAL_NAME
        self.restore_intent_path = self.root / _RESTORE_PENDING_NAME
        self.backend = backend
        self.engine = _wallpaper_engine if os.name == "nt" and type(backend) is WindowsDesktopWallpaperBackend else None

    def load(self) -> _Journal:
        try:
            with self.journal_path.open("rb") as stream:
                content = stream.read(_MAX_JOURNAL_BYTES + 1)
        except FileNotFoundError:
            return _Journal()
        try:
            if len(content) > _MAX_JOURNAL_BYTES:
                raise ValueError("Wallpaper journal exceeds its size limit")
            data = json.loads(content)
            if data["version"] != 1 or data["state"] not in {
                "idle", "active", "restore_pending", "released", "manual_pending",
            }:
                raise ValueError("Unknown wallpaper journal state")
            original = _Original.load(data["original"]) if data["original"] is not None else None
            pending = _Copy.load(data["pending_apply"], "applied") if data["pending_apply"] is not None else None
            last = _Copy.load(data["last_applied"], "applied") if data["last_applied"] is not None else None
            state = data["state"]
            previous = data.get("manual_previous_state")
            if (state == "idle") != (original is None) or (original is None and (pending or last)):
                raise ValueError("Incomplete wallpaper journal")
            if state == "manual_pending":
                if pending is None or previous not in ("idle", "active", "restore_pending", "released"):
                    raise ValueError("Incomplete manual wallpaper operation")
            elif previous is not None:
                raise ValueError("Unexpected manual wallpaper operation")
            return _Journal(state, original, pending, last, previous)
        except (AttributeError, KeyError, RecursionError, TypeError, ValueError) as error:
            raise OSError("Wallpaper recovery journal is unreadable") from error

    def save(self, record: _Journal) -> _Journal:
        payload = json.dumps({"version": 1, **asdict(record)}, default=str, ensure_ascii=False)
        _atomic_write(self.journal_path, payload.encode("utf-8"))
        return record

    def _store(self, picture: _Picture, role: str) -> _Copy:
        digest = picture.sha256
        result = _Copy(f"{role}-{digest}.{picture.extension}", digest)
        if (path := self._copy_path(result)).exists():
            self._verify(result)
        else:
            _atomic_write(path, picture.data)
        return result

    def _verify(self, copy: _Copy) -> Path:
        path = self._copy_path(copy)
        if not self._same_bytes(path, copy):
            raise OSError("Wallpaper recovery copy does not match its digest")
        return path

    def _copy_path(self, copy: _Copy) -> Path:
        directory = self.root / "applied" if copy.filename.startswith("applied-") else self.root
        return directory / copy.filename

    @staticmethod
    def _check_bytes(path: Path, copy: _Copy) -> bool:
        try:
            return hashlib.sha256(_read_bounded(path)).hexdigest() == copy.sha256
        except ValueError:
            return False

    def _same_bytes(self, path: Path, copy: _Copy) -> bool:
        try:
            return self._check_bytes(path, copy)
        except OSError:
            return False

    def _copy_snapshot(self, original: _Original, copy: _Copy) -> WallpaperSnapshot:
        return WallpaperSnapshot(self._copy_path(copy), original.snapshot.style, original.snapshot.tile)

    def _matches_copy(self, current: WallpaperSnapshot, original: _Original, copy: _Copy | None) -> bool:
        if copy is None or not current.same_picture_and_layout(self._copy_snapshot(original, copy)):
            return False
        # If a file at our managed path was replaced by another image, ownership is ambiguous.
        path = self._copy_path(copy)
        try:
            path.stat()
        except FileNotFoundError:
            return True
        return self._check_bytes(path, copy)

    def recover(self, record: _Journal) -> tuple[_Journal, WallpaperSnapshot | None]:
        original = record.original
        if original is None or record.state == "released":
            return record, None
        try:
            current = self.backend.snapshot()
        except WallpaperUnsupportedError:
            return self.save(replace(record, state="released", manual_previous_state=None)), None
        if record.state == "manual_pending":
            record = self._recover_manual(record, original, current)
        elif self._matches_copy(current, original, record.pending_apply):
            record = self.save(replace(record, pending_apply=None, last_applied=record.pending_apply))
        elif self._matches_copy(current, original, record.last_applied):
            if record.pending_apply is not None:
                record = self.save(replace(record, pending_apply=None))
        elif current.same_picture_and_layout(original.snapshot) or self._matches_copy(current, original, original.backup):
            if record.state == "restore_pending":
                record = self._finish_restore(original)
            elif record.last_applied is not None or not self._same_bytes(current.path, original.backup):
                record = self.save(replace(record, state="released"))
            elif record.pending_apply is not None:
                record = self.save(replace(record, pending_apply=None))
        else:
            record = self.save(replace(record, state="released"))
        return record, current

    def _recover_manual(self, record: _Journal, original: _Original, current: WallpaperSnapshot) -> _Journal:
        previous = record.manual_previous_state
        if self._matches_copy(current, original, record.pending_apply):
            return self.save(_Journal("released", original, last_applied=record.pending_apply))
        if previous in ("active", "restore_pending") and self._matches_copy(current, original, record.last_applied):
            return self.save(_Journal(previous, original, last_applied=record.last_applied))
        at_original = (
            current.same_picture_and_layout(original.snapshot) and self._same_bytes(current.path, original.backup)
        ) or self._matches_copy(current, original, original.backup)
        if at_original and previous in ("idle", "active", "restore_pending") and record.last_applied is None:
            return self.save(_Journal())
        return self.save(_Journal("released", original))

    def observe(self, *, manual: bool = False) -> _Observation:
        record = self.load()
        if record.state == "released" and not manual:
            raise _ManualWallpaperChange
        if (not manual and record.state == "active" and self.engine is not None and record.original is not None
                and record.original.engine is not None and self.engine.visible_session() is not None):
            # The user resumed the live background. Do not keep stopping it on each form change.
            self.save(replace(record, state="released", manual_previous_state=None))
            raise _ManualWallpaperChange
        try:
            current = self.backend.snapshot()
        except WallpaperUnsupportedError:
            if record.original is not None and record.state != "released":
                self.save(replace(record, state="released", manual_previous_state=None))
            raise
        try:
            digest = hashlib.sha256(_read_bounded(current.path)).hexdigest()
        except FileNotFoundError:
            digest = None
        return _Observation(current, digest)

    def _write_desktop(
        self, target: WallpaperSnapshot, current: WallpaperSnapshot, authorized: Callable[[], bool],
        source_matches: Callable[[], bool],
    ) -> bool:
        if not authorized():
            return False
        if not current.same_picture_and_layout(self.backend.snapshot()) or not source_matches():
            raise _ManualWallpaperChange
        if native_apply := getattr(self.backend, "apply_authorized", None):
            try:
                return native_apply(target, expected=current, authorized=authorized)
            except WallpaperChangedError as error:
                raise _ManualWallpaperChange from error
        if not current.same_picture_and_layout(self.backend.snapshot()):
            raise _ManualWallpaperChange
        if not authorized():
            return False
        self.backend.apply(target, expected=current)
        return True

    def apply(
        self, picture: _Picture, observation: _Observation, authorized: Callable[[], bool],
        confirm_context: Callable[[], bool], *, manual: bool = False,
    ) -> bool:
        if not authorized():
            return False
        record, current = self.recover(self.load())
        if record.state == "restore_pending" and not manual:
            if not confirm_context():
                return False
            if self.restore(authorized=authorized):
                # This operation deliberately changed the desktop before applying a new picture.
                observation = self.observe()
            record, current = self.recover(self.load())
        if record.state == "released" and not manual:
            raise _ManualWallpaperChange
        if current is None:
            current = observation.snapshot
        elif not current.same_picture_and_layout(observation.snapshot):
            raise _ManualWallpaperChange
        original = record.original if record.state != "released" else None
        if (manual and original is None and record.original is not None and record.original.engine is not None
                and self._matches_copy(current, record.original, record.last_applied)):
            # A second manual selection still belongs to the same desktop hand-off.
            original = record.original
        last_applied = record.last_applied if original is not None else None
        if original is None:
            original_picture = _read_picture(current.path)
            if original_picture.sha256 != observation.sha256:
                raise _ManualWallpaperChange
            if (not manual and original_picture.sha256 == picture.sha256
                    and (self.engine is None or self.engine.visible_session() is None)):
                return False
            original = _Original(current, self._store(original_picture, "original"))
        else:
            self._verify(original.backup)
            if last_applied is not None and last_applied.sha256 == picture.sha256:
                self._verify(last_applied)
                if manual:
                    if not authorized():
                        return False
                    if not current.same_picture_and_layout(self.backend.snapshot()):
                        raise _ManualWallpaperChange
                    self.save(replace(record, state="released"))
                return manual
        pending = self._store(picture, "applied")
        if manual:
            record = self.save(_Journal("manual_pending", original, pending, last_applied, record.state))
        else:
            record = self.save(_Journal("active", original, pending, last_applied))
        target = self._copy_snapshot(original, pending)
        previous_copy = record.last_applied or original.backup
        if not confirm_context():
            return False
        if not self._write_desktop(target, current, authorized, lambda: self._check_bytes(current.path, previous_copy)):
            return False
        if not self._matches_copy(self.backend.snapshot(), original, pending):
            raise OSError("Windows did not confirm the new desktop wallpaper")
        self.save(_Journal("released" if manual else "active", original, last_applied=pending))
        return True

    def reveal_picture(self, authorized: Callable[[], bool]) -> bool:
        """Only yield a live renderer after Windows confirms our exact managed file."""
        if self.engine is None or not authorized():
            return False
        session = self.engine.visible_session()
        if session is None:
            return False
        record = self.load()
        original, copy = record.original, record.last_applied
        if original is None or copy is None or record.pending_apply is not None:
            return False

        prepared = False

        def prepare_stop() -> bool:
            nonlocal prepared
            if not authorized():
                return False
            expected = self._copy_snapshot(original, copy)
            if not self.backend.snapshot().same_picture_and_layout(expected) or not self._check_bytes(expected.path, copy):
                return False
            if not prepared:
                # Only a verified renderer may enter the recovery journal.
                # Persist before dispatch so an interruption is recoverable.
                self.save(replace(record, original=replace(original, engine=session)))
                prepared = True
            return authorized()

        try:
            if self.engine.yield_desktop(session, prepare_stop):
                return True
        except (OSError, AttributeError):
            if prepared and self.engine.visible_session() == session:
                # A failed stop is not a user resuming playback. The next
                # committed form may still need to reveal its wallpaper.
                self.save(record)
            raise
        if prepared:
            self.save(record)  # No stop was sent.
        return False

    def _finish_restore(self, original: _Original) -> _Journal:
        if original.engine is not None and self.engine is not None:
            self.engine.resume(original.engine)
        return self.save(_Journal())

    def restore(
        self, *, authorized: Callable[[], bool], relinquish: bool = False, explicit: bool = False,
        fresh_opt_in: bool = False,
    ) -> bool:
        if not authorized():
            return False
        record = self.load()
        if record.state == "manual_pending":
            record, _ = self.recover(record)
        if (record.state == "released" and record.original is not None and record.original.engine is not None
                and record.last_applied is not None and (explicit or relinquish)
                and self._matches_copy(self.backend.snapshot(), record.original, record.last_applied)):
            if explicit:
                record = replace(record, state="active")
            elif self.engine is not None and self.engine.visible_session() is None:
                # Keep the Restore button usable after a manual selection,
                # even when the app restarts with automatic sync disabled.
                if fresh_opt_in and authorized():
                    # Carry the original forward without flashing it on screen.
                    self.save(replace(record, state="active"))
                return False
        started_restore = record.state == "active"
        if started_restore:
            record = self.save(replace(record, state="restore_pending"))
        try:
            record, current = self.recover(record)
            original = record.original
            if original is None:
                return False
            if record.state == "released":
                # An owner change or startup recovery cannot renew consent after a manual change.
                if relinquish and authorized():
                    self.save(_Journal())
                return False
            if current is None or record.last_applied is None:
                self.save(_Journal())
                return False
            fallback = self._verify(original.backup)
            target = original.snapshot
            if not self._same_bytes(target.path, original.backup):
                target = WallpaperSnapshot(fallback, target.style, target.tile)
        except (OSError, ValueError, WallpaperUnsupportedError):
            if started_restore and not authorized():
                self.save(replace(record, state="active"))
            raise
        try:
            if not self._write_desktop(
                target, current, authorized, lambda: self._matches_copy(current, original, record.last_applied),
            ):
                if started_restore:
                    # A revoked operation never reached the desktop write.
                    self.save(replace(record, state="active"))
                return False
        except _ManualWallpaperChange:
            self.recover(record)
            return False
        if not target.same_picture_and_layout(self.backend.snapshot()):
            raise OSError("Windows did not confirm the original desktop wallpaper")
        self._finish_restore(original)
        return True

    @staticmethod
    def _native_paths(snapshot: WallpaperSnapshot) -> tuple[Path, ...]:
        return tuple(path for path in (snapshot.path, snapshot.registry_path, snapshot.spi_path) if path is not None)

    def _reclaim_directories(self) -> tuple[tuple[Path, str], ...]:
        if not self._is_managed_directory(self.root):
            return ()
        applied = self.root / "applied"
        if self._is_managed_directory(applied):
            return (self.root, "original"), (applied, "applied")
        return ((self.root, "original"),)

    def recover_claims(self) -> None:
        """Restore interrupted claims unless Windows uses their current pathname."""
        for directory, role in self._reclaim_directories():
            for quarantine in directory.glob(f"{_RECLAIM_PREFIX}{role}-*"):
                name = quarantine.name.removeprefix(_RECLAIM_PREFIX)
                if _MANAGED_COPY.fullmatch(name) and self._is_managed_directory(quarantine):
                    self._restore_claim(quarantine, directory / name)

    def _restore_claim(self, quarantine: Path, original: Path) -> None:
        claimed = quarantine / original.name
        try:
            info = claimed.lstat()
        except FileNotFoundError:
            pass
        else:
            if self._is_link(info) or not stat.S_ISREG(info.st_mode):
                return
            try:
                if claimed.resolve() in self._desktop_paths():
                    return
            except (OSError, WallpaperUnsupportedError):
                # Windows may still use either name. Make the old name available
                # without moving the claim or replacing a newly selected file.
                try:
                    os.link(claimed, original, follow_symlinks=False)
                except FileExistsError:
                    pass
                return
            try:
                if os.name == "nt":
                    claimed.rename(original)  # Windows rename fails if the destination exists.
                else:
                    os.link(claimed, original, follow_symlinks=False)
                    claimed.unlink()
            except FileExistsError:
                # An earlier inconclusive observation may have retained both
                # names for this file. Never overwrite a different original.
                original_info = original.lstat()
                if self._is_link(original_info) or not info.st_ino or not os.path.samestat(info, original_info):
                    return
                claimed.unlink()
        quarantine.rmdir()

    def _reclaim_copy(
        self, path: Path, info: os.stat_result, record: _Journal, has_pending: Callable[[], bool],
    ) -> bool:
        quarantine = path.with_name(f"{_RECLAIM_PREFIX}{path.name}")
        try:
            quarantine.mkdir()
        except FileExistsError:
            return False
        claimed = quarantine / path.name
        try:
            path.rename(claimed)
            if self.load() != record:
                raise RuntimeError("Wallpaper journal changed during reclamation")
            if has_pending():
                return False
            desktop = self._desktop_paths()
            if path.resolve() in desktop or claimed.resolve() in desktop or has_pending():
                return False
            try:
                path.lstat()
            except FileNotFoundError:
                pass
            else:
                return False
            final = claimed.lstat()
            if self._is_link(final) or file_identity(final) != file_identity(info):
                return False
            claimed.unlink()
            return True
        finally:
            self._restore_claim(quarantine, path)

    def _desktop_paths(self) -> set[Path]:
        return {item.resolve() for item in self._native_paths(self.backend.snapshot())}

    def reclaim(self, has_pending: Callable[[], bool], active_paths: tuple[Path, ...]) -> None:
        """Collect verified managed files only when the journal and Windows agree."""
        try:
            if has_pending():
                return
            record = self.load()
            protected = set(active_paths)
            if record.original is not None:
                protected.update(self._native_paths(record.original.snapshot))
                protected.add(self._copy_path(record.original.backup))
            for copy in (record.pending_apply, record.last_applied):
                if copy is not None:
                    protected.add(self._copy_path(copy))
            protected = {path.resolve() for path in protected}
            removed = 0
            inspected = 0
            for directory, role in self._reclaim_directories():
                with os.scandir(directory) as entries:
                    for entry in entries:
                        inspected += 1
                        if has_pending() or removed >= 16 or inspected > 256:
                            return
                        match = _MANAGED_COPY.fullmatch(entry.name)
                        if match is None or match[1] != role:
                            continue
                        path = directory / entry.name
                        info = path.lstat()
                        if (not info.st_ino or self._is_link(info) or not stat.S_ISREG(info.st_mode)
                                or path.resolve() in protected):
                            continue
                        if not self._check_bytes(path, _Copy(entry.name, match[2])):
                            continue
                        if path.resolve() in self._desktop_paths():
                            continue
                        # Windows can select this name during the journal read.
                        # Recheck both only after moving the file out of that name.
                        if self._reclaim_copy(path, info, record, has_pending):
                            removed += 1
        except (OSError, RuntimeError, ValueError):
            # An inaccessible preview, unsupported background mode, or invalid
            # journal leaves ownership unproven. Keep the copies for a later pass.
            return

    @staticmethod
    def _is_link(info: os.stat_result) -> bool:
        return stat.S_ISLNK(info.st_mode) or bool(
            getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
        )

    @classmethod
    def _is_managed_directory(cls, path: Path) -> bool:
        try:
            info = path.lstat()
        except FileNotFoundError:
            return False
        return stat.S_ISDIR(info.st_mode) and not cls._is_link(info)


@dataclass(frozen=True, slots=True)
class _Context:
    instance_id: str
    pet_id: str
    form_id: str | None
    generation: int


@dataclass(frozen=True, slots=True, eq=False)
class _Work:
    kind: str
    epoch: int
    cancelled: Event
    context: _Context | None = None
    paths: tuple[Path, ...] = ()
    digest: str | None = None
    observation: _Observation | None = None
    request_official: bool = False
    restore: bool = False
    relinquish: bool = False
    explicit_restore: bool = False
    fresh_opt_in: bool = False

    def authorized(self) -> bool:
        return not self.cancelled.is_set()


@dataclass(frozen=True, slots=True)
class _Result:
    message: str = ""
    observation: _Observation | None = None
    valid_binding: bool = False
    manual_applied: bool = False
    failed: bool = False


@dataclass(slots=True)
class _Authorization:
    work: _Work
    answered: Event
    allowed: bool = False


class _WallpaperWorker:
    """Serialize desktop mutations and keep at most one pending job of each kind."""

    _SLOTS = ("reconcile", "restore", "owner_loss", "wallpaper", "binding")

    def __init__(
        self, transaction: _DesktopTransaction, completed: Callable[[_Work, _Result], None],
        check_context: Callable[[_Authorization], None],
    ) -> None:
        self._transaction = transaction
        self._completed = completed
        self._check_context = check_context
        self._lock = Condition()
        self._pending: dict[str, _Work] = {}
        self._closing = False
        self._thread: Thread | None = None
        self._next_warning = 0.0

    def _warn(self, message: str, error: Exception) -> None:
        now = monotonic()
        if now >= self._next_warning:
            self._next_warning = now + _RETRY_SECONDS[0]
            _LOGGER.warning(message, type(error).__name__)

    def _start(self) -> None:
        if self._thread is None:
            self._thread = Thread(target=self._run, daemon=True, name="DesktopCompanionWallpaper")
            self._thread.start()

    def submit(self, slot: str, work: _Work) -> None:
        with self._lock:
            if self._closing:
                return
            if previous := self._pending.get(slot):
                previous.cancelled.set()
            self._pending[slot] = work
            self._start()
            self._lock.notify()

    def close(self, restore: _Work | None) -> None:
        if restore is not None:
            # An in-flight worker may still write the journal or outlast shutdown.
            # Persist the restore request independently of its journal writes.
            try:
                _atomic_write(self._transaction.restore_intent_path, b"restore_pending\n")
            except OSError as error:
                _LOGGER.warning("Could not persist wallpaper restore intent (%s)", type(error).__name__)
        with self._lock:
            self._closing = True
            for job in self._pending.values():
                job.cancelled.set()
            self._pending.clear()
            if restore is not None:
                self._pending["restore"] = restore
                self._start()
            self._lock.notify()

    def wait(self, timeout: float) -> bool:
        worker = self._thread
        if worker is None:
            return True
        return wait_for_wallpaper_worker(worker, timeout)

    def _has_pending(self) -> bool:
        with self._lock:
            return any(work.authorized() for work in self._pending.values())

    def _confirm_context(self, work: _Work) -> bool:
        if work.context is None or not work.authorized():
            return work.authorized()
        request = _Authorization(work, Event())
        try:
            self._check_context(request)
        except RuntimeError:
            return False  # Qt owner has been disposed
        deadline = monotonic() + 2.0
        while work.authorized() and monotonic() < deadline:
            if request.answered.wait(0.025):
                return request.allowed and work.authorized()
        if work.authorized():
            raise TimeoutError("Wallpaper authorization timed out")
        return False

    def _run(self) -> None:
        with ExitStack() as lifetime:
            apartment_error = None
            try:
                lifetime.enter_context(desktop_wallpaper_apartment())
            except OSError as error:
                apartment_error = type(error).__name__
                self._warn("Wallpaper COM initialization failed (%s)", error)
            # Leave the exception handler before entering the long-lived loop.
            self._drain(apartment_error)

    def _drain(self, apartment_error: str | None) -> None:
        while True:
            with self._lock:
                self._lock.wait_for(lambda: bool(self._pending) or self._closing)
                if not self._pending:
                    return
                slot = next(slot for slot in self._SLOTS if slot in self._pending)
                work = self._pending.pop(slot)
            if not work.authorized():
                continue
            result = self._execute(work, apartment_error)
            if work.authorized():
                try:
                    self._completed(work, result)
                except RuntimeError:
                    pass  # Qt owner has been disposed

    def _execute(self, work: _Work, apartment_error: str | None) -> _Result:
        transaction = self._transaction
        try:
            if work.kind == "validate":
                validate_local_wallpaper(work.paths[0])
                return _Result(valid_binding=True)
            if apartment_error is not None:
                return self._failure_result(work)
            transaction.recover_claims()
            if work.kind in ("reconcile", "restore"):
                record = transaction.load()
                restore_intent = transaction.restore_intent_path.is_file()
                if work.restore or record.state == "restore_pending" or restore_intent:
                    restored = transaction.restore(
                        authorized=work.authorized, relinquish=work.relinquish, explicit=work.explicit_restore,
                        fresh_opt_in=work.fresh_opt_in,
                    )
                    if restore_intent and work.authorized():
                        transaction.restore_intent_path.unlink(missing_ok=True)
                else:
                    restored = False
                    if record.state != "idle":
                        transaction.recover(record)
                transaction.reclaim(self._has_pending, ())
                return _Result("已恢复原桌面壁纸。" if restored else "")
            return self._set_wallpaper(work)
        except _ManualWallpaperChange:
            if work.kind == "manual":
                return _Result("桌面壁纸已由其他操作更改，已保留当前设置。")
            return _Result("已保留手动设置的壁纸。重新开启联动后继续跟随。")
        except WallpaperUnsupportedError:
            return _Result("当前 Windows 背景模式无法安全恢复，已保留桌面设置。", failed=True)
        except (OSError, ValueError) as error:
            self._warn("Wallpaper sync operation failed (%s)", error)
            return self._failure_result(work)

    @staticmethod
    def _failure_result(work: _Work) -> _Result:
        if work.kind in ("reconcile", "restore"):
            return _Result("原壁纸恢复失败。备份已保留，可重试。")
        if work.kind == "validate":
            return _Result("无法使用绑定的本地壁纸。")
        return _Result("壁纸备份或应用失败，可重新尝试。", failed=True)

    def _set_wallpaper(self, work: _Work) -> _Result:
        transaction = self._transaction
        if not work.paths and not work.request_official:
            return _Result()
        observation = work.observation or transaction.observe(manual=work.kind == "manual")
        failure = ""
        for path in work.paths:
            if not work.authorized():
                return _Result()
            try:
                picture = _read_picture(path, for_application=True, expected_sha256=work.digest)
            except (OSError, ValueError) as error:
                self._warn("Wallpaper read failed (%s)", error)
                if work.kind == "manual":
                    return _Result("壁纸备份或应用失败，可重新尝试。")
                if work.kind == "official":
                    return _Result("官方壁纸文件无法读取。", failed=True)
                failure = "无法使用绑定的本地壁纸。"
                continue
            applied = transaction.apply(
                picture, observation, work.authorized, lambda: self._confirm_context(work),
                manual=work.kind == "manual",
            )
            manual = work.kind == "manual"
            message = "已设置桌面壁纸。" if manual else "已更新桌面壁纸。"
            if applied:
                try:
                    if transaction.reveal_picture(work.authorized):
                        message = "已显示桌面壁纸。Wallpaper Engine 已停止播放，恢复原壁纸时会继续播放。"
                except (OSError, AttributeError) as error:
                    self._warn("Wallpaper Engine hand-off failed (%s)", error)
                    message = "Windows 已换图。Wallpaper Engine 仍可能遮住壁纸，请在其托盘菜单中停止播放。"
            if work.authorized():
                transaction.reclaim(self._has_pending, work.paths)
            return _Result(message, manual_applied=manual) if applied else _Result()
        return _Result(failure, observation if work.request_official else None,
                       failed=bool(failure) and not work.request_official)


class WallpaperSyncController(QObject):
    """Resolve GUI-owned preferences and publish results from the wallpaper worker."""

    stateChanged = Signal()
    _official_resolved = Signal(int, object)
    _worker_completed = Signal(object, object)
    _authorization_requested = Signal(object)

    def __init__(
        self,
        *,
        backend: DesktopWallpaperBackend | None = None,
        state_root: Path | None = None,
        user_wallpaper: UserWallpaperLookup | None = None,
        request_official: OfficialWallpaperRequest | None = None,
        context_is_current: ContextCheck | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if backend is None:
            backend = WindowsDesktopWallpaperBackend()
        transaction = _DesktopTransaction(state_root if state_root is not None else default_sync_root(), backend)
        self._worker = _WallpaperWorker(transaction, self._worker_completed.emit, self._authorization_requested.emit)
        self._user_wallpaper = user_wallpaper
        self._request_official = request_official
        # Keep supporting injected three-argument resolvers. The application's
        # bound download service also offers catalog preflight and failure reporting.
        service = getattr(request_official, "__self__", None)
        self._downloads = service if isinstance(service, WallpaperDownloadController) else None
        self._cancel_official: Callable[[], None] | None = None
        self._context_is_current = context_is_current
        self._enabled = False
        self._owner_instance_id: str | None = None
        self._restore_on_exit = False
        self._configured = False
        self._migrating = False
        self._closed = False
        self._contexts: dict[str, _Context] = {}
        self._retired_generations: dict[str, int] = {}
        self._epoch = 0
        self._retry_step = 0
        self._retry_at = 0.0
        self._next_warning = 0.0
        self._cancelled = Event()
        self._options_cancelled = Event()
        self._restore_cancelled = Event()
        self._owner_loss_cancelled = Event()
        self._manual_generation = 0
        self._manual_intent: int | None = None
        self._refresh_after_manual = False
        self._manual_work: _Work | None = None
        self._binding_work: _Work | None = None
        self._binding_done: Callable[[], None] | None = None
        self._pending_official: tuple[int, _Context, _Observation] | None = None
        self.message = ""
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.setInterval(_DEBOUNCE_MS)
        self._timer.timeout.connect(self._resolve)
        self._official_resolved.connect(self._receive_official, Qt.ConnectionType.QueuedConnection)
        self._worker_completed.connect(self._completed, Qt.ConnectionType.QueuedConnection)
        self._authorization_requested.connect(self._authorize, Qt.ConnectionType.QueuedConnection)

    def _set_message(self, message: str) -> None:
        if self.message != message:
            self.message = message
            self.stateChanged.emit()

    def set_options(self, enabled: bool, owner_instance_id: str | None, restore_on_exit: bool) -> None:
        if self._closed:
            return
        first = not self._configured
        previous = self._enabled, self._owner_instance_id
        restore_changed = self._restore_on_exit != restore_on_exit
        self._configured = True
        self._enabled = enabled
        self._owner_instance_id = owner_instance_id or None
        self._restore_on_exit = restore_on_exit
        if not first and previous == (self._enabled, self._owner_instance_id):
            if restore_changed and self._retry_step:
                self.refresh()
            return
        self._options_cancelled.set()
        self._options_cancelled = Event()
        self._owner_loss_cancelled.set()
        fresh_opt_in = not first and enabled and not previous[0]
        if fresh_opt_in or (previous[0] and not enabled):
            self._cancel_manual()
        self.refresh()
        needs_restore = not enabled or self._owner_instance_id is None
        self._worker.submit("reconcile", _Work(
            "reconcile", self._epoch, self._options_cancelled,
            restore=needs_restore or fresh_opt_in, relinquish=not enabled or fresh_opt_in,
            fresh_opt_in=fresh_opt_in,
        ))

    @Slot(str, str, str, int)
    def on_context_committed(self, instance_id: str, pet_id: str, form_id: str | None, generation: int) -> None:
        if self._closed or generation <= self._retired_generations.get(instance_id, -1):
            return
        context = _Context(instance_id, pet_id, form_id or None, generation)
        previous = self._contexts.get(instance_id)
        if previous is not None and (previous == context or generation < previous.generation):
            return
        self._retired_generations.pop(instance_id, None)
        self._contexts[instance_id] = context
        if instance_id == self._owner_instance_id:
            self._owner_loss_cancelled.set()
            self._refresh_automatic()

    def on_generation_changed(self, instance_id: str, generation: int) -> None:
        if self._closed:
            return
        context = self._contexts.get(instance_id)
        if context is not None and context.generation < generation:
            self._contexts.pop(instance_id)
            self._retired_generations[instance_id] = generation - 1
            if instance_id == self._owner_instance_id:
                self._invalidate()

    def on_instance_closed(self, instance_id: str) -> None:
        if self._closed:
            return
        context = self._contexts.pop(instance_id, None)
        if context is not None:
            self._retired_generations[instance_id] = context.generation
        if instance_id == self._owner_instance_id:
            self._invalidate()
            self._owner_loss_cancelled.set()
            if self._manual_intent is None:
                self._owner_loss_cancelled = Event()
                self._worker.submit("owner_loss", _Work(
                    "restore", self._epoch, self._owner_loss_cancelled, restore=True, relinquish=not self._enabled,
                ))

    def set_storage_migrating(self, migrating: bool) -> None:
        if self._migrating != migrating:
            self._migrating = migrating
            if migrating:
                self._cancel_manual()
            self.refresh()

    def _invalidate(self) -> None:
        self._cancelled.set()
        self._cancelled = Event()
        self._epoch += 1
        self._pending_official = None
        self._timer.stop()
        cancel, self._cancel_official = self._cancel_official, None
        if cancel is not None:
            cancel()

    def _current(self) -> _Context | None:
        if (
            self._closed or self._migrating or self._manual_intent is not None
            or not self._enabled or self._owner_instance_id is None
        ):
            return None
        context = self._contexts.get(self._owner_instance_id)
        if context is not None and self._context_is_current is not None:
            if not self._context_is_current(context.instance_id, context.pet_id, context.form_id, context.generation):
                return None
        return context

    def refresh(self) -> None:
        """Explicit refresh, configuration and binding changes bypass automatic backoff."""
        self._reset_retry()
        self._refresh_automatic()

    def _reset_retry(self) -> None:
        self._retry_step = 0
        self._retry_at = 0.0

    def _retry_automatic(self) -> None:
        delay = _RETRY_SECONDS[self._retry_step]
        self._retry_step = min(self._retry_step + 1, len(_RETRY_SECONDS) - 1)
        self._retry_at = monotonic() + delay
        self._timer.start(delay * 1000)

    def environment_changed(self) -> None:
        # Applying our own wallpaper also sends WM_SETTINGCHANGE. Only a failed
        # follower needs a new probe. A manual takeover must stay released.
        if not self._closed and self._retry_step:
            self.refresh()

    def _refresh_automatic(self) -> None:
        self._invalidate()
        if self._manual_intent is not None:
            self._refresh_after_manual = True
            return
        if self._current() is not None:
            self._timer.start(max(_DEBOUNCE_MS, round((self._retry_at - monotonic()) * 1000)))

    @Slot()
    def _resolve(self) -> None:
        if (context := self._current()) is None:
            return
        paths = []
        if self._user_wallpaper is not None:
            levels = (context.form_id, None) if context.form_id is not None else (None,)
            for form_id in levels:
                try:
                    path = self._user_wallpaper(context.pet_id, form_id)
                    if path is not None:
                        paths.append(Path(path))
                except (OSError, ValueError):
                    self._set_message("无法使用绑定的本地壁纸。")
        request_official = self._request_official is not None and (
            self._downloads is None or self._downloads.has_official_candidate(context.pet_id, context.form_id)
        )
        if paths or request_official:
            self._worker.submit("wallpaper", _Work(
                "local", self._epoch, self._cancelled, context=context,
                paths=tuple(paths), request_official=request_official,
            ))
        else:
            self._reset_retry()

    @Slot(object)
    def _authorize(self, request: _Authorization) -> None:
        work = request.work
        try:
            request.allowed = work.authorized() and work.epoch == self._epoch and work.context == self._current()
        finally:
            request.answered.set()

    @Slot(object, object)
    def _completed(self, work: _Work, result: _Result) -> None:
        if self._closed or not work.authorized():
            return
        if work is self._manual_work:
            self._manual_work = self._manual_intent = None
            refresh, self._refresh_after_manual = self._refresh_after_manual, False
            if refresh and not result.manual_applied:
                self._refresh_automatic()
        if work.kind == "validate":
            if work is self._binding_work:
                callback = self._binding_done
                self._binding_work = self._binding_done = None
                if result.valid_binding and callback is not None:
                    callback()
                elif result.message:
                    self._set_message(result.message)
            return
        if work.context is not None and (work.epoch != self._epoch or work.context != self._current()):
            return
        if work.kind in ("local", "official"):
            if result.failed:
                self._retry_automatic()
            elif result.observation is None:
                self._reset_retry()
        if result.message or work.kind not in ("reconcile", "restore"):
            self._set_message(result.message)
        if result.observation is not None and work.context is not None:
            self._resolve_official(work.epoch, work.context, result.observation)

    def _resolve_official(self, epoch: int, context: _Context, observation: _Observation) -> None:
        if self._request_official is None:
            return
        self._pending_official = (epoch, context, observation)
        emit = self._official_resolved.emit

        def completed(result: VerifiedWallpaper | None | _Result) -> None:
            try:
                emit(epoch, result)
            except RuntimeError:
                pass  # Qt owner has been disposed

        try:
            if self._downloads is not None:
                cancel = self._downloads.request_official(
                    context.pet_id, context.form_id, completed, failed=lambda: completed(_Result(failed=True)),
                )
            else:
                cancel = self._request_official(context.pet_id, context.form_id, completed)
            if callable(cancel):
                if epoch == self._epoch:
                    self._cancel_official = cancel
                else:
                    cancel()
        except (OSError, ValueError, RuntimeError) as error:
            if epoch != self._epoch or context != self._current():
                return
            self._pending_official = None
            now = monotonic()
            if now >= self._next_warning:
                self._next_warning = now + _RETRY_SECONDS[0]
                _LOGGER.warning("Wallpaper resolution failed (%s)", type(error).__name__)
            self._retry_automatic()
            self._set_message("无法获取此宠物的官方壁纸。")

    @Slot(int, object)
    def _receive_official(self, epoch: int, result: VerifiedWallpaper | None | _Result) -> None:
        pending = self._pending_official
        if pending is None or pending[0] != epoch or pending[1] != self._current():
            return
        self._pending_official = None
        self._cancel_official = None
        if isinstance(result, _Result) and result.failed:
            self._retry_automatic()
            self._set_message("无法获取此宠物的官方壁纸。")
            return
        if result is None:
            self._reset_retry()
            return
        if (not isinstance(result, VerifiedWallpaper) or not isinstance(result.sha256, str)
                or not _SHA256.fullmatch(result.sha256)):
            self._set_message("官方壁纸文件无法读取。")
            self._retry_automatic()
            return
        self._worker.submit("wallpaper", _Work(
            "official", epoch, self._cancelled, context=pending[1], paths=(result.path,),
            digest=result.sha256, observation=pending[2],
        ))

    def validate_binding(self, path: Path, done: Callable[[], None]) -> None:
        if self._closed:
            return
        self.cancel_binding_validation()
        work = _Work("validate", self._epoch, Event(), paths=(path,))
        self._binding_work, self._binding_done = work, done
        self._worker.submit("binding", work)

    def cancel_binding_validation(self) -> None:
        if self._binding_work is not None:
            self._binding_work.cancelled.set()
        self._binding_work = self._binding_done = None

    def begin_manual_intent(self) -> int:
        """Reserve a selection before starting its asynchronous download."""
        self._manual_generation += 1
        intent_id = self._manual_generation
        if not self._closed and not self._migrating:
            refresh = self._refresh_after_manual or self._timer.isActive() or self._pending_official is not None
            self._cancel_manual()
            self._manual_intent = self._manual_generation
            self._refresh_after_manual = refresh
            self._invalidate()
        return intent_id

    def is_manual_intent_current(self, intent_id: int) -> bool:
        return not self._closed and not self._migrating and self._manual_intent == intent_id

    def cancel_manual_intent(self, intent_id: int) -> None:
        if self.is_manual_intent_current(intent_id):
            refresh = self._refresh_after_manual
            self._cancel_manual()
            if refresh:
                self._refresh_automatic()

    def set_manual_wallpaper(self, path: Path, expected_sha256: str, intent_id: int | None = None) -> bool:
        """Queue a selection only if no newer selection or restore superseded it."""
        if self._closed or self._migrating:
            return False
        if intent_id is not None and (not self.is_manual_intent_current(intent_id) or self._manual_work is not None):
            return False
        if not isinstance(expected_sha256, str) or not _SHA256.fullmatch(expected_sha256):
            if intent_id is not None:
                self.cancel_manual_intent(intent_id)
            self._set_message("壁纸备份或应用失败，可重新尝试。")
            return False
        if intent_id is None:
            intent_id = self.begin_manual_intent()
            if not self.is_manual_intent_current(intent_id):
                return False
        self._reset_retry()
        self._restore_cancelled.set()
        self._owner_loss_cancelled.set()
        self._manual_work = _Work("manual", self._epoch, Event(), paths=(path,), digest=expected_sha256)
        self._worker.submit("wallpaper", self._manual_work)
        return True

    def _cancel_manual(self) -> None:
        self._manual_intent = None
        self._refresh_after_manual = False
        if self._manual_work is not None:
            self._manual_work.cancelled.set()
            self._manual_work = None

    def restore(self) -> None:
        if not self._closed:
            self._invalidate()
            self._reset_retry()
            self._cancel_manual()
            self._owner_loss_cancelled.set()
            self._restore_cancelled.set()
            self._restore_cancelled = Event()
            self._worker.submit("restore", _Work(
                "restore", self._epoch, self._restore_cancelled, restore=True, relinquish=not self._enabled,
                explicit_restore=True,
            ))

    def shutdown(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._invalidate()
        self._cancel_manual()
        self._options_cancelled.set()
        self._restore_cancelled.set()
        self._owner_loss_cancelled.set()
        self.cancel_binding_validation()
        restore = (
            _Work("restore", self._epoch, Event(), restore=True, relinquish=not self._enabled)
            if self._restore_on_exit else None
        )
        self._worker.close(restore)

    def wait_for_shutdown(self, timeout: float) -> bool:
        return self._worker.wait(timeout)

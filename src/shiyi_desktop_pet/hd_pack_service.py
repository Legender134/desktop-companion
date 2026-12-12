"""Optional HD resource pack catalog, SHA-256 verified download, and local management."""

from __future__ import annotations

from collections import deque
from collections.abc import Iterator, Mapping
from concurrent.futures import Future, wait
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
import hmac
import json
import logging
import os
from pathlib import Path
import shutil
import stat
import threading
import time
from typing import TYPE_CHECKING, Any, Callable
import urllib.error
import urllib.request
from uuid import uuid4

from PySide6.QtCore import QObject, Qt, Signal, Slot

from . import _pack_archive_io
from ._animation_atlas import _inspect_atlases
from ._catalog_signing import catalog_signature_required, verified_catalog
from ._pack_archive_io import (
    PACK_RECEIPT_NAME as _RECEIPT_NAME,
    InstallSettingsState, PackRemovalJournal, PackSwapJournal, catalog_http_url, checked_directory, contained_path, download_size,
    open_http, pack_content_digest, path_info, read_bounded, recover_pack_install_journals, response_http_url, safe_extract_zip,
    stream_download, validate_http_url as _validate_http_url, write_pack_record,
)
from ._pet_manifest import _load_manifest
from ._pet_pack_files import _MANIFEST_NAME, _read_manifest, is_valid_pet_id
from ._predecessor import verify_predecessor, verify_predecessor_identity
from .large_install_gate import ConfirmLargeInstall, InstallRequest, confirm_install_request
from .product import PRODUCT_VERSION, resolve_server_url
from .update_service import DownloadCancelledError, format_size

if TYPE_CHECKING:
    from .settings import SettingsStore


_LOGGER = logging.getLogger(__name__)
_DOWNLOAD_CHUNK_BYTES = 64 * 1024
_MAX_CATALOG_BYTES = 512 * 1024
_MAX_EXTRACTED_BYTES = 4 * 1024**3
_MAX_ZIP_ENTRIES = 8192
_MAX_RECEIPT_BYTES = 16 * 1024
_PACK_INSTALL_LOCK = threading.RLock()
_ACTIVE_PACK_DOWNLOADS: dict[Path, threading.Event] = {}
_PENDING_PACK_INSTALLS: set[Path] = set()
_RETIRING_PACK_INSTALLS: set[Path] = set()


def _is_valid_sha256(value: object) -> bool:
    return (
        isinstance(value, str)
        and len(value) == 64
        and all(character in "0123456789abcdefABCDEF" for character in value)
    )


def _read_receipt(pack_dir: Path | None) -> dict:
    """Read the digest from a regular, app-written pack receipt."""
    if pack_dir is None:
        return {}
    try:
        # Close the receipt before the installer can rename its directory on Windows.
        with _PACK_INSTALL_LOCK:
            checked_directory(pack_dir)
            pack_info = pack_dir.lstat()
            receipt = pack_dir / _RECEIPT_NAME
            info = path_info(receipt)
            if info is None or not stat.S_ISREG(info.st_mode) or info.st_size > _MAX_RECEIPT_BYTES:
                return {}
            flags = os.O_RDONLY | getattr(os, "O_BINARY", 0) | getattr(os, "O_NOFOLLOW", 0)
            flags |= getattr(os, "O_NONBLOCK", 0)
            with os.fdopen(os.open(receipt, flags), "rb") as file:
                if not (os.path.samestat(info, os.fstat(file.fileno()))
                        and os.path.samestat(pack_info, pack_dir.lstat())):
                    return {}
                raw = file.read(_MAX_RECEIPT_BYTES + 1)
        if len(raw) > _MAX_RECEIPT_BYTES:
            return {}
        payload = json.loads(raw.decode("utf-8"))
    except (OSError, ValueError, RecursionError):
        return {}
    return payload if isinstance(payload, dict) else {}


def installed_pack_size(pack_dir: Path | None) -> int:
    size = _read_receipt(pack_dir).get("installed_size_bytes")
    return size if type(size) is int and size >= 0 else 0


def read_installed_pack_sha256(pack_dir: Path | None) -> str:
    payload = _read_receipt(pack_dir)
    sha256 = payload.get("sha256") if isinstance(payload, dict) else None
    return sha256.lower() if _is_valid_sha256(sha256) else ""


def cleanup_previous_packs(root: Path, *, settings: InstallSettingsState | None = None) -> frozenset[Path]:
    """Recover journaled installs. Older backups have no settings commit evidence."""
    def validate_successor(target: Path) -> bool:
        try:
            if not _has_pack_manifest(target):
                return False
            manifest_path, successor = _read_manifest(target)
            definition = _load_manifest(successor, manifest_path, is_bundled=False)
            if definition.pet_id != target.name:
                return False
            _inspect_atlases(definition, definition.icon_atlas or definition.atlases[0].key)
            return True
        except (OSError, ValueError):
            _LOGGER.warning("Could not validate installed pack %s", target)
            return False

    return recover_pack_install_journals(
        root, settings=settings, validate_successor=validate_successor, busy=_pack_swap_busy,
    )


def _pack_swap_busy(target: Path) -> bool:
    with _PACK_INSTALL_LOCK:
        return (target in _ACTIVE_PACK_DOWNLOADS or target in _PENDING_PACK_INSTALLS
                or target in _RETIRING_PACK_INSTALLS)


def pack_has_update(pack_dir: Path | None, remote_sha256: str) -> bool:
    """Treat legacy installs without a receipt as eligible for an update."""
    if pack_dir is None or not _is_valid_sha256(remote_sha256):
        return False
    return read_installed_pack_sha256(pack_dir) != remote_sha256.strip().lower()


def _retire_pack_directories(journals: list[PackRemovalJournal], retired: threading.Event) -> None:
    def remove() -> None:
        complete = True
        for journal in journals:
            try:
                journal.finish(committed=True)
            except (OSError, ValueError, RecursionError):
                complete = False
                _LOGGER.exception("Could not retire pack directory %s", journal.removed)
        if complete:
            retired.set()

    try:
        threading.Thread(target=remove, name="DesktopCompanionPackCleanup", daemon=True).start()
    except RuntimeError:
        _LOGGER.exception("Could not schedule pack removal cleanup")


@dataclass(slots=True)
class PackInstallTransaction:
    """A published pack awaiting verification, with its predecessor retained."""

    directory: Path
    _journal: PackSwapJournal
    _file_access: PackFileAccess | None
    _change: PackFileChange | None
    _state: str = field(default="pending", init=False)
    _receipt_written: bool = field(default=False, init=False)
    _rollback_barriers: tuple[threading.Event, ...] = field(default=(), init=False)
    _retired: threading.Event = field(default_factory=threading.Event, init=False)
    _install_release: Callable[[], None] | None = field(default=None, init=False, repr=False)
    _verifying: bool = field(default=False, init=False, repr=False)

    @classmethod
    def swap(
        cls, target: Path, staged: Path, receipt: dict[str, str | int],
        file_access: PackFileAccess | None, change: PackFileChange | None, *, content_sha256: str,
        vault: Path | None = None, check_cancelled: Callable[[], None] | None = None,
    ) -> PackInstallTransaction:
        """Reserve the target while the worker verifies and moves the predecessor."""
        with _PACK_INSTALL_LOCK:
            if target in _PENDING_PACK_INSTALLS or target in _RETIRING_PACK_INSTALLS:
                raise OSError("资源包正在验证，请稍后重试。")
            _PENDING_PACK_INSTALLS.add(target)
        try:
            checked_directory(staged)
            journal = PackSwapJournal.begin(
                target, staged, receipt, content_sha256, vault=vault, check_cancelled=check_cancelled,
            )
            transaction = cls(target, journal, file_access, change)
            try:
                transaction._publish(staged, check_cancelled)
            except BaseException:
                with _PACK_INSTALL_LOCK:
                    rolled_back = journal.rollback()
                    if rolled_back is not None:
                        _RETIRING_PACK_INSTALLS.add(target)
                        transaction._finish_cleanup(rolled_back.finish_rollback)
                raise
        except BaseException:
            with _PACK_INSTALL_LOCK:
                _PENDING_PACK_INSTALLS.discard(target)
            raise
        with _PACK_INSTALL_LOCK:
            if change is not None:
                transaction._install_release, change._install_release = change._install_release, None
        return transaction

    def _publish(self, staged: Path, check_cancelled: Callable[[], None] | None) -> None:
        journal = self._journal
        proof = journal.predecessor_proof
        verify_predecessor(self.directory, proof)
        with _PACK_INSTALL_LOCK:
            if check_cancelled is not None:
                check_cancelled()
            checked_directory(staged.parent)
            if _pack_archive_io._directory_identity(staged) != journal.candidate:
                raise OSError("候选资源包已发生变化。")
            verify_predecessor_identity(self.directory, proof)
            if proof is not None:
                if path_info(journal.backup) is not None:
                    raise OSError("资源包备份路径已被占用。")
                _pack_archive_io.durable_pack_replace(self.directory, journal.backup)
            verify_predecessor_identity(self.directory, None)
            _pack_archive_io.durable_pack_replace(staged, self.directory)
        if proof is not None:
            # Catch a same-directory write between verification and the rename.
            # Rollback returns the modified original, including the late file.
            verify_predecessor(journal.backup, proof)
        if check_cancelled is not None:
            check_cancelled()

    @property
    def committed(self) -> bool:
        return self._state == "committed"

    @property
    def transaction_id(self) -> str:
        return self._journal.transaction_id

    def prepare_commit(self, previous_settings_digest: str | None = None) -> threading.Event | None:
        """Write the receipt and return the acknowledgement for journal retirement."""
        with _PACK_INSTALL_LOCK:
            if self._state != "pending":
                return None
            if not self._receipt_written:
                target = checked_directory(self.directory)
                if (_pack_archive_io._directory_identity(target) != self._journal.candidate
                        or path_info(target / _RECEIPT_NAME) is not None):
                    raise OSError("候选目录或安装收据已被替换。")
                if previous_settings_digest is not None:
                    self._journal = self._journal.with_settings(previous_settings_digest)
                write_pack_record(target / _RECEIPT_NAME, self._journal.receipt)
                self._receipt_written = True
            return self._retired

    def commit(self, *, settings_transaction_id: str | None = None) -> None:
        with _PACK_INSTALL_LOCK:
            if self._state != "pending":
                return
            self.prepare_commit()
            if self._journal.previous_settings_digest is None:
                self._journal = self._journal.commit_standalone()
            elif settings_transaction_id != self._journal.transaction_id:
                raise ValueError("Settings did not commit this pack install")
            journal = self._journal
            self._state = "committed"
            if self._change is not None:
                self._change.committed = True
            _PENDING_PACK_INSTALLS.remove(self.directory)
            _RETIRING_PACK_INSTALLS.add(self.directory)

        try:
            self._finish_cleanup(
                lambda: journal.finish(lambda _target: True, verify_content=journal.predecessor is not None),
                background=journal.predecessor is not None, notify_on_failure=True,
            )
        finally:
            self._release_finished_install()

    def _release_finished_install(self) -> None:
        with _PACK_INSTALL_LOCK:
            if self._state == "pending" or self._verifying:
                return
            release, self._install_release = self._install_release, None
        if release is not None:
            release()

    def _finish_cleanup(
        self, cleanup: Callable[[], None], *, background: bool = True, notify_on_failure: bool = False,
    ) -> None:
        access = self._file_access

        def finished() -> None:
            with _PACK_INSTALL_LOCK:
                _RETIRING_PACK_INSTALLS.discard(self.directory)
            if access is not None:
                access._end_retirement(self.transaction_id)

        def retire() -> None:
            try:
                cleanup()
            except (OSError, ValueError, RecursionError):
                _LOGGER.exception("Could not retire pack install %s", self._journal.path)
                if notify_on_failure and self._file_access is not None:
                    try:
                        self._file_access.recoveryRequired.emit(self.directory)
                    except RuntimeError:
                        pass  # The next startup can reconcile after shutdown.
            else:
                self._retired.set()
            finally:
                finished()

        if access is not None:
            access._begin_retirement(self.transaction_id)
        if not background:
            retire()
        else:
            try:
                threading.Thread(target=retire, name="DesktopCompanionPackCleanup", daemon=True).start()
            except RuntimeError:
                finished()
                _LOGGER.exception("Could not schedule pack install cleanup for %s", self.directory)
                if notify_on_failure and access is not None:
                    try:
                        access.recoveryRequired.emit(self.directory)
                    except RuntimeError:
                        pass

    def defer_rollback(self, barriers: tuple[threading.Event, ...]) -> None:
        with _PACK_INSTALL_LOCK:
            self._rollback_barriers += barriers

    def rollback(self, *, settings: InstallSettingsState | None = None) -> bool:
        with _PACK_INSTALL_LOCK:
            if self._state != "pending":
                return self._state == "rolled_back"
            if not self._journal.can_rollback(settings) or any(not barrier.is_set() for barrier in self._rollback_barriers):
                return False
            rolled_back = self._journal.rollback()
            self._state = "rolled_back"
            _PENDING_PACK_INSTALLS.remove(self.directory)
            if rolled_back is not None:
                _RETIRING_PACK_INSTALLS.add(self.directory)
        try:
            if rolled_back is not None:
                self._journal = rolled_back
                self._finish_cleanup(rolled_back.finish_rollback)
            if self._change is not None:
                self._change.rolled_back = True
                if self._change.finished.is_set() and self._file_access is not None:
                    self._file_access.changeFinished.emit(self._change)
        finally:
            self._release_finished_install()
        return True


@dataclass(slots=True, eq=False)
class PackFileChange:
    directory: Path
    finished: threading.Event = field(default_factory=threading.Event)
    rolled_back: bool = False
    release_barriers: tuple[threading.Event, ...] = ()
    committed: bool = False
    _install_release: Callable[[], None] | None = field(default=None, init=False, repr=False)

    @property
    def blocks_playback(self) -> bool:
        return not self.finished.is_set() or not self.rolled_back

    def wait_for_release(self, cancel: threading.Event | None = None) -> None:
        """Wait for detached decoders before moving their pack directory."""
        for barrier in self.release_barriers:
            if cancel is None:
                barrier.wait()
                continue
            while not barrier.wait(0.05):
                if cancel.is_set():
                    raise DownloadCancelledError("已取消安装。")
        if cancel is not None and cancel.is_set():
            raise DownloadCancelledError("已取消安装。")


class PackFileAccess(QObject):
    """Close GUI-owned media before a worker renames its pack directory."""

    releaseRequested = Signal(object)
    changeFinished = Signal(object)
    recoveryRequired = Signal(object)
    _handoff = Signal(object, object, object)
    _verify = Signal(object, object)

    def __init__(self, parent: QObject, *, release: Callable[[PackFileChange], None] | None = None) -> None:
        super().__init__(parent)
        self._release = release
        self._verify_queue: deque[tuple[Callable[[], None], Future[None]]] = deque()
        self._verifying = False
        self._install_condition = threading.Condition()
        self._installing_pets: set[str] = set()
        self._retiring: set[str] = set()
        self._handoff.connect(self._release_on_gui)
        self._verify.connect(self._verify_on_gui)

    def _begin_retirement(self, transaction_id: str) -> None:
        with self._install_condition:
            self._retiring.add(transaction_id)

    def _end_retirement(self, transaction_id: str) -> None:
        with self._install_condition:
            self._retiring.discard(transaction_id)
            self._install_condition.notify_all()

    def wait_for_retirements(self, deadline: float) -> bool:
        with self._install_condition:
            return self._install_condition.wait_for(
                lambda: not self._retiring, timeout=max(0.0, deadline - time.monotonic()),
            )

    @Slot(object, object)
    def _verify_on_gui(self, verify: Callable[[], None], result: Future[None]) -> None:
        # Preparing the opening frames dispatches a nested Qt event loop. Let
        # that loop receive other requests while one verifier owns activation.
        self._verify_queue.append((verify, result))
        if self._verifying:
            return
        self._verifying = True
        try:
            while self._verify_queue:
                verify, result = self._verify_queue.popleft()
                if not result.set_running_or_notify_cancel():
                    continue
                try:
                    verify()
                except BaseException as error:
                    result.set_exception(error)
                else:
                    result.set_result(None)
        finally:
            self._verifying = False

    def verify_install(
        self, transaction: PackInstallTransaction, verify: Callable[[], None], cancel: threading.Event,
        on_committed: Callable[[], None],
    ) -> None:
        def verify_if_active() -> None:
            if cancel.is_set():
                raise DownloadCancelledError("已取消安装。")
            verify()
            if not transaction.committed:
                raise RuntimeError("资源包验证未提交。")
            on_committed()

        result: Future[None] = Future()
        with _PACK_INSTALL_LOCK:
            transaction._verifying = True
        try:
            self._verify.emit(verify_if_active, result)
            while not wait((result,), timeout=0.05).done:
                if cancel.is_set() and result.cancel():
                    raise DownloadCancelledError("已取消安装。")
            result.result()
        except BaseException:
            transaction.rollback()
            raise
        finally:
            with _PACK_INSTALL_LOCK:
                transaction._verifying = False
            transaction._release_finished_install()

    @staticmethod
    @contextmanager
    def reading() -> Iterator[None]:
        """Keep pack paths stable while the registry scans and commits its selection."""
        with _PACK_INSTALL_LOCK:
            yield

    @staticmethod
    def pending_install_directories() -> frozenset[Path]:
        with _PACK_INSTALL_LOCK:
            return frozenset(_PENDING_PACK_INSTALLS)

    @staticmethod
    def retiring_install_directories() -> frozenset[Path]:
        with _PACK_INSTALL_LOCK:
            return frozenset(_RETIRING_PACK_INSTALLS)

    @Slot(object, object, object)
    def _release_on_gui(
        self, change: PackFileChange, ready: Future[None], cancel: threading.Event | None,
    ) -> None:
        if not ready.set_running_or_notify_cancel():
            return
        try:
            if cancel is not None and cancel.is_set():
                raise DownloadCancelledError("已取消安装。")
            try:
                if self._release is not None:
                    self._release(change)
            finally:
                # Signals notify observers. Qt does not propagate slot exceptions.
                self.releaseRequested.emit(change)
        except BaseException as error:
            ready.set_exception(error)
        else:
            ready.set_result(None)

    def _wait_for_install_turn(self, pet_id: str, cancel: threading.Event | None) -> Callable[[], None]:
        key = pet_id.casefold()
        with self._install_condition:
            while key in self._installing_pets:
                if cancel is not None and cancel.is_set():
                    raise DownloadCancelledError("已取消安装。")
                self._install_condition.wait(0.05)
            if cancel is not None and cancel.is_set():
                raise DownloadCancelledError("已取消安装。")
            self._installing_pets.add(key)

        def release() -> None:
            with self._install_condition:
                self._installing_pets.remove(key)
                self._install_condition.notify_all()

        return release

    @contextmanager
    def changing(
        self, target: Path, cancel: threading.Event | None, *, installing_pet: str | None = None,
    ) -> Iterator[PackFileChange]:
        change = PackFileChange(target.parent.resolve() / target.name)
        ready: Future[None] = Future()
        if installing_pet is not None:
            # A tier and its add-ons share one registry selection. Reserve it
            # before any handoff can revoke the current installer’s readers.
            change._install_release = self._wait_for_install_turn(installing_pet, cancel)
        try:
            # AutoConnection runs directly for a GUI removal and queues a worker handoff.
            # Wait outside the install lock so GUI cancellation/shutdown can always proceed.
            self._handoff.emit(change, ready, cancel)
            while not ready.done() and not wait((ready,), timeout=0.05).done:
                if cancel is not None and cancel.is_set() and ready.cancel():
                    raise DownloadCancelledError("已取消安装。")
            ready.result()
            change.wait_for_release(cancel)
            yield change
        except BaseException:
            change.rolled_back = True
            raise
        finally:
            change.finished.set()
            try:
                self.changeFinished.emit(change)
            finally:
                if change._install_release is not None:
                    change._install_release()


def _claim_pack_download(target: Path, cancel: threading.Event) -> bool:
    key = target.parent.resolve() / target.name
    with _PACK_INSTALL_LOCK:
        if _pack_swap_busy(key):
            return False
        _ACTIVE_PACK_DOWNLOADS[key] = cancel
        return True


def _release_pack_download(target: Path, cancel: threading.Event) -> None:
    key = target.parent.resolve() / target.name
    with _PACK_INSTALL_LOCK:
        if _ACTIVE_PACK_DOWNLOADS.get(key) is cancel:
            del _ACTIVE_PACK_DOWNLOADS[key]


def _has_pack_manifest(target: Path) -> bool:
    try:
        checked_directory(target)
        info = path_info(target / _MANIFEST_NAME)
        return info is not None and stat.S_ISREG(info.st_mode)
    except (OSError, ValueError):
        return False


@contextmanager
def quarantine_pack_directories(
    directories: tuple[Path, ...], *, settings_store: SettingsStore | None = None,
) -> Iterator[None]:
    """Remove pack paths reversibly until their replacement selection is saved."""
    removals: list[PackRemovalJournal] = []
    token, retired = uuid4().hex, threading.Event()

    def bind_settings(previous_digest: str) -> threading.Event:
        for journal in removals:
            journal.bind_settings(previous_digest)
        return retired

    with _PACK_INSTALL_LOCK:
        try:
            for directory in directories:
                target = contained_path(directory.parent, directory.name)
                key = target.parent.resolve() / target.name
                if key in _PENDING_PACK_INSTALLS or key in _RETIRING_PACK_INSTALLS:
                    raise OSError("资源包正在验证，请稍后重试。")
                active = _ACTIVE_PACK_DOWNLOADS.get(key)
                if active is not None:
                    active.set()
                # A standalone removal uses the identity-preserving move as
                # its commit. Selection changes commit all paths via one INI.
                journal = PackRemovalJournal.begin(target, token=token, standalone=settings_store is None)
                removals.append(journal)
                _pack_archive_io.durable_pack_replace(target, journal.removed)
            with settings_store.committing_install(token, bind_settings) if settings_store is not None else nullcontext():
                yield
        except BaseException:
            for journal in reversed(removals):
                try:
                    journal.finish(committed=False)
                except (OSError, ValueError):
                    _LOGGER.exception("Could not restore uncommitted pack %s from %s", journal.directory, journal.removed)
            raise
    _retire_pack_directories(removals, retired)


def _remove_pet_pack(
    target: Path, *, require_manifest: bool = False, file_access: PackFileAccess | None = None,
) -> bool:
    try:
        target = contained_path(target.parent, target.name)
    except (OSError, ValueError):
        return False
    key = target.parent.resolve() / target.name
    access = file_access.changing(target, None) if file_access is not None else nullcontext()
    with access, _PACK_INSTALL_LOCK:
        if key in _PENDING_PACK_INSTALLS or key in _RETIRING_PACK_INSTALLS:
            raise OSError("资源包正在验证，请稍后重试。")
        active = _ACTIVE_PACK_DOWNLOADS.get(key)
        if active is not None:
            active.set()
        try:
            target = contained_path(target.parent, target.name)
            info = path_info(target)
        except (OSError, ValueError):
            return False
        if info is None or not stat.S_ISDIR(info.st_mode):
            return False
        if require_manifest and not _has_pack_manifest(target):
            return False
        shutil.rmtree(target)
        return True


@dataclass(frozen=True, slots=True)
class HdPackEntry:
    pet_id: str
    display_name: str
    version: str = "1.0.0"
    fps: int = 24
    resolution: str = ""
    pixel_ratio: float = 2.0
    description: str = ""
    filename: str = ""
    download_url: str = ""
    sha256: str = ""
    size_bytes: int | None = None
    updated_at: str = ""
    expanded_size_bytes: int | None = None

    @classmethod
    def from_dict(cls, data: dict[str, Any], server_url: str = "") -> HdPackEntry:
        pet_id = str(data.get("pet_id", "") or "").strip()
        if not is_valid_pet_id(pet_id):
            raise ValueError(f"无效的宠物 ID：{pet_id}")
        download_url = str(data.get("download_url", "") or "").strip()
        if download_url.startswith("//"):
            raise ValueError("无效的高清资源包下载地址。")
        if download_url:
            download_url = catalog_http_url(server_url, download_url) if server_url else _validate_http_url(download_url)
        try:
            fps = max(1, int(data.get("fps", 24) or 24))
        except (TypeError, ValueError):
            fps = 24
        try:
            pixel_ratio = max(1.0, float(data.get("pixel_ratio", 2.0) or 2.0))
        except (TypeError, ValueError):
            pixel_ratio = 2.0
        size_bytes = download_size(data.get("size_bytes"))
        return cls(
            pet_id=pet_id,
            display_name=str(data.get("display_name", pet_id) or pet_id).strip(),
            version=str(data.get("version", "1.0.0") or "1.0.0").strip(),
            fps=fps,
            resolution=str(data.get("resolution", "") or "").strip(),
            pixel_ratio=pixel_ratio,
            description=str(data.get("description", "") or "").strip(),
            filename=str(data.get("filename", "") or "").strip(),
            download_url=download_url,
            sha256=str(data.get("sha256", "") or "").strip().lower(),
            size_bytes=size_bytes,
            updated_at=str(data.get("updated_at", "") or "").strip(),
            expanded_size_bytes=download_size(data.get("expanded_size_bytes")),
        )


@dataclass(frozen=True, slots=True)
class HdPackTaskState:
    phase: str = "idle"  # idle | downloading | extracting | error
    bytes_downloaded: int = 0
    bytes_total: int | None = None
    message: str = ""
    is_update: bool = False
    install_verified: bool = False


def fetch_hd_pack_catalog(
    server_url: str,
    *,
    timeout: float = 10.0,
    opener: Callable[..., Any] | None = None,
    public_keys: Mapping[str, str] | None = None,
    require_signature: bool | None = None,
) -> tuple[HdPackEntry, ...]:
    base = _validate_http_url(server_url).rstrip("/")
    url = f"{base}/api/v1/hd-packs"
    request = urllib.request.Request(
        url,
        headers={
            "Accept": "application/json",
            "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}",
        },
        method="GET",
    )
    open_fn = opener or open_http
    try:
        with open_fn(request, timeout=timeout) as response:
            source = response_http_url(response, url)
            raw = read_bounded(response, _MAX_CATALOG_BYTES, label="高清资源包列表", error_type=RuntimeError)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"高清资源包服务器响应异常（HTTP {error.code}）。") from error
    except urllib.error.URLError as error:
        raise RuntimeError("无法连接到杭州高清资源包服务器，请检查网络连接。") from error
    except TimeoutError as error:
        raise RuntimeError("获取高清资源包列表超时，请稍后重试。") from error
    except OSError as error:
        raise RuntimeError(f"网络请求失败：{error}") from error

    data = verified_catalog(
        raw, "hd-packs", public_keys=public_keys, require_signature=catalog_signature_required(require_signature),
    )
    raw_packs = data.get("packs")
    if not isinstance(raw_packs, list):
        return ()
    entries: list[HdPackEntry] = []
    for item in raw_packs:
        if not isinstance(item, dict):
            continue
        try:
            entries.append(HdPackEntry.from_dict(item, server_url=source))
        except ValueError:
            continue
    return tuple(entries)


def _safe_extract_pet_zip(
    zip_path: Path, staging_dir: Path, pet_id: str, *, is_bundled: bool, pack_name: str,
    cancel_event: threading.Event | None = None,
    existing_dir: Path | None = None,
    expanded_size_bytes: int | None = None,
) -> Path:
    """Extract a pet ZIP into a fresh staging directory and validate its manifest."""
    pet_stage = contained_path(staging_dir, pet_id)

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消安装。")

    safe_extract_zip(
        zip_path, pet_stage, max_entries=_MAX_ZIP_ENTRIES, max_bytes=_MAX_EXTRACTED_BYTES,
        root_name=pet_id, forbidden_names=(_RECEIPT_NAME,), check_cancelled=check_cancelled, label=pack_name,
        existing_dir=existing_dir, expected_expanded_size=expanded_size_bytes,
    )

    manifest_path, manifest = _read_manifest(pet_stage)
    definition = _load_manifest(manifest, manifest_path, is_bundled=is_bundled)
    if definition.pet_id != pet_id:
        raise ValueError(f"资源包内宠物 ID（{definition.pet_id}）与目标（{pet_id}）不匹配。")
    _inspect_atlases(definition, definition.icon_atlas or definition.atlases[0].key)
    return pet_stage


def download_and_install_hd_pack(
    entry: HdPackEntry,
    hd_root: Path,
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 45.0,
    opener: Callable[..., Any] | None = None,
    file_access: PackFileAccess | None = None,
    defer_commit: bool = False,
) -> Path | PackInstallTransaction:
    return _download_and_install_pet_pack(
        entry.pet_id, entry.download_url, entry.sha256, entry.size_bytes, hd_root,
        is_bundled=True, pack_name="高清资源包",
        progress_cb=progress_cb, phase_cb=phase_cb, cancel_event=cancel_event,
        timeout=timeout, opener=opener, file_access=file_access, defer_commit=defer_commit,
        expanded_size_bytes=entry.expanded_size_bytes,
    )


def _download_and_install_pet_pack(
    pet_id: str,
    download_url: str,
    sha256: str,
    size_bytes: int | None,
    target_root: Path,
    *,
    is_bundled: bool,
    pack_name: str,
    progress_cb: Callable[[int, int | None], None] | None,
    phase_cb: Callable[[str], None] | None,
    cancel_event: threading.Event | None,
    timeout: float,
    opener: Callable[..., Any] | None,
    file_access: PackFileAccess | None = None,
    defer_commit: bool = False,
    expanded_size_bytes: int | None = None,
) -> Path | PackInstallTransaction:
    if not is_valid_pet_id(pet_id):
        raise ValueError(f"无效的宠物 ID：{pet_id}")
    if not _is_valid_sha256(sha256):
        raise ValueError(f"{pack_name}缺少有效的 SHA-256 校验值。")
    size_bytes = download_size(size_bytes)
    if size_bytes is not None and size_bytes > _MAX_EXTRACTED_BYTES:
        raise ValueError(f"{pack_name}超过下载大小上限。")
    if expanded_size_bytes is not None and expanded_size_bytes > _MAX_EXTRACTED_BYTES:
        raise ValueError(f"{pack_name}超过解压大小上限。")
    url = _validate_http_url(download_url, pack_name=pack_name)
    request = urllib.request.Request(
        url,
        headers={"User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
        method="GET",
    )
    open_fn = opener or open_http

    def check_cancelled() -> None:
        if cancel_event is not None and cancel_event.is_set():
            raise DownloadCancelledError("已取消下载。")

    with _PACK_INSTALL_LOCK:
        check_cancelled()
        target_dir = contained_path(target_root, pet_id)
        target_root = target_dir.parent
        tmp_dir = checked_directory(target_root / ".tmp", create=True)
        token = uuid4().hex[:10]
        staging_dir = contained_path(tmp_dir, f"{pet_id}-{token}")
        staging_dir.mkdir()
    part_path = staging_dir / "pack.zip.part"

    try:
        check_cancelled()
        with open_fn(request, timeout=timeout) as response, part_path.open("xb") as output:
            downloaded, actual_zip_sha256 = stream_download(
                response, output, max_bytes=_MAX_EXTRACTED_BYTES, expected_size=size_bytes,
                progress_cb=progress_cb, check_cancelled=check_cancelled, disk_path=staging_dir,
                chunk_size=_DOWNLOAD_CHUNK_BYTES, label=pack_name,
            )
        if downloaded <= 0:
            raise RuntimeError(f"下载的{pack_name}为空。")
        if not hmac.compare_digest(actual_zip_sha256, sha256.lower()):
            raise ValueError(f"{pack_name} SHA-256 校验失败，已自动清理。")

        if phase_cb is not None:
            phase_cb("extracting")
        contents_dir = staging_dir / "contents"
        contents_dir.mkdir()
        pet_stage = _safe_extract_pet_zip(
            part_path, contents_dir, pet_id, is_bundled=is_bundled, pack_name=pack_name,
            cancel_event=cancel_event, existing_dir=target_dir,
            expanded_size_bytes=expanded_size_bytes,
        )
        content_sha256, installed_size = pack_content_digest(pet_stage, check_cancelled)
        receipt: dict[str, str | int] = {
            "sha256": actual_zip_sha256, "size_bytes": downloaded, "installed_size_bytes": installed_size,
        }

        access = (
            file_access.changing(target_dir, cancel_event, installing_pet=pet_id if defer_commit else None)
            if file_access is not None else nullcontext()
        )
        with access as change:
            for attempt in range(5):
                try:
                    check_cancelled()
                    target_dir = contained_path(target_root, pet_id)
                    transaction = PackInstallTransaction.swap(
                        target_dir, pet_stage, receipt, file_access, change, content_sha256=content_sha256,
                        check_cancelled=check_cancelled,
                    )
                except OSError as error:
                    # An old preloader may briefly hold a Windows file handle while it reads.
                    if getattr(error, "winerror", None) not in {32, 33} or attempt == 4:
                        raise
                    time.sleep(0.05)
                else:
                    break
            if defer_commit:
                return transaction
            try:
                transaction.commit()
            except BaseException:
                transaction.rollback()
                raise
        return target_dir
    finally:
        with _PACK_INSTALL_LOCK:
            try:
                checked_directory(staging_dir)
                shutil.rmtree(staging_dir)
                checked_directory(tmp_dir).rmdir()
            except (OSError, ValueError):
                pass


class HdPackController(QObject):
    """Non-blocking Qt controller for optional HD pet resource packs."""

    stateChanged = Signal()
    packInstalled = Signal(str)
    packRemoved = Signal(str)

    _catalogFinished = Signal(bool, object, str, bool)
    _taskProgress = Signal(str, object, object)
    _taskPhase = Signal(str, str)
    _taskFinished = Signal(str, bool, str, bool, bool)

    def __init__(
        self,
        *,
        server_url: str | None = None,
        hd_root: Path | None = None,
        catalog_fetcher: Callable[[str], tuple[HdPackEntry, ...]] | None = None,
        installer: Callable[..., Path | PackInstallTransaction] | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.hd_root = Path(hd_root) if hd_root is not None else Path.cwd() / "hd-packs"
        self._fetch_catalog = catalog_fetcher or fetch_hd_pack_catalog
        self._install_pack = installer or download_and_install_hd_pack
        self.file_access: PackFileAccess | None = None
        self.install_verifier: Callable[[str, str, PackInstallTransaction], None] | None = None
        self.storage_switch_in_progress: Callable[[], bool] = lambda: False
        self.confirm_large_install: ConfirmLargeInstall | None = None
        self.entry_resolver: Callable[[HdPackEntry], HdPackEntry] | None = None
        self._logger = logger or _LOGGER

        self._catalog: tuple[HdPackEntry, ...] = ()
        self.catalog_received_ns = 0
        self._catalog_loading = False
        self._catalog_loaded = False
        self._catalog_error = ""
        self._tasks: dict[str, HdPackTaskState] = {}
        self._cancels: dict[str, threading.Event] = {}
        self.progress_pet_id: str | None = None
        self._stopped = False

        self._catalogFinished.connect(self._on_catalog_finished, Qt.ConnectionType.QueuedConnection)
        self._taskProgress.connect(self._on_task_progress, Qt.ConnectionType.QueuedConnection)
        self._taskPhase.connect(self._on_task_phase, Qt.ConnectionType.QueuedConnection)
        self._taskFinished.connect(self._on_task_finished, Qt.ConnectionType.QueuedConnection)

    @property
    def catalog(self) -> tuple[HdPackEntry, ...]:
        if self.entry_resolver is not None:
            return tuple(self.entry_resolver(entry) for entry in self._catalog)
        return self._catalog

    @property
    def catalog_loading(self) -> bool:
        return self._catalog_loading

    @property
    def catalog_loaded(self) -> bool:
        return self._catalog_loaded

    @property
    def catalog_error(self) -> str:
        return self._catalog_error

    @property
    def is_busy(self) -> bool:
        return bool(self._cancels)

    def set_hd_root(self, hd_root: Path) -> None:
        self.hd_root = Path(hd_root)
        self.stateChanged.emit()

    def raw_entry_for(self, pet_id: str) -> HdPackEntry | None:
        return next((item for item in self._catalog if item.pet_id == pet_id), None)

    def entry_for(self, pet_id: str) -> HdPackEntry | None:
        entry = self.raw_entry_for(pet_id)
        if entry is not None and self.entry_resolver is not None:
            return self.entry_resolver(entry)
        return entry

    def task_for(self, pet_id: str) -> HdPackTaskState:
        return self._tasks.get(pet_id, HdPackTaskState())

    def active_pet_ids(self) -> tuple[str, ...]:
        return tuple(pid for pid, task in self._tasks.items() if task.phase in {"downloading", "extracting"})

    def is_installed(self, pet_id: str) -> bool:
        if not is_valid_pet_id(pet_id):
            return False
        target = self.hd_root / pet_id
        manifest = target / _MANIFEST_NAME
        try:
            return not (target.is_symlink() or target.is_junction() or manifest.is_symlink()) and manifest.is_file()
        except OSError:
            return False

    def installed_sha256(self, pet_id: str) -> str:
        return read_installed_pack_sha256(self.hd_root / pet_id) if self.is_installed(pet_id) else ""

    def has_update(self, pet_id: str) -> bool:
        entry = self.entry_for(pet_id)
        return (
            entry is not None
            and self.is_installed(pet_id)
            and pack_has_update(self.hd_root / pet_id, entry.sha256)
        )

    def updatable_pet_ids(self) -> tuple[str, ...]:
        return tuple(entry.pet_id for entry in self._catalog if self.has_update(entry.pet_id))

    def installed_size_bytes(self, pet_id: str) -> int:
        return installed_pack_size(self.hd_root / pet_id)

    def refresh_catalog(self, *, silent: bool = False) -> bool:
        if self._stopped or self._catalog_loading:
            return False
        self._catalog_loading = True
        if not silent:
            self._catalog_error = ""
        self.stateChanged.emit()
        worker = threading.Thread(
            target=self._run_catalog_fetch,
            args=(silent,),
            name="DesktopCompanionHdCatalog",
            daemon=True,
        )
        worker.start()
        return True

    def _run_catalog_fetch(self, silent: bool) -> None:
        try:
            entries = self._fetch_catalog(self.server_url)
        except Exception as error:
            if not self._stopped:
                self._catalogFinished.emit(False, (), str(error), silent)
            return
        if not self._stopped:
            self._catalogFinished.emit(True, entries, "", silent)

    def _on_catalog_finished(self, ok: bool, entries: object, error: str, silent: bool) -> None:
        self._catalog_loading = False
        if self._stopped:
            return
        if ok and isinstance(entries, tuple):
            self._catalog = entries
            self.catalog_received_ns = time.monotonic_ns()
            self._catalog_loaded = True
            self._catalog_error = ""
        else:
            self._logger.warning("HD pack catalog fetch failed: %s", error)
            if not silent:
                self._catalog_error = error or "无法获取高清资源包列表。"
        self.stateChanged.emit()

    def download_pack(self, pet_id: str) -> bool:
        def resolve() -> InstallRequest[HdPackEntry] | None:
            if self._stopped or self.storage_switch_in_progress() or pet_id in self._cancels:
                return None
            entry = self.entry_for(pet_id)
            if entry is None:
                return None
            return InstallRequest(self.hd_root, entry, entry.size_bytes, self.is_installed(pet_id))

        request = confirm_install_request(resolve, self.confirm_large_install, lambda: self.download_pack(pet_id))
        if request is None:
            return False
        root, entry, is_update = request.root, request.entry, request.is_update
        cancel = threading.Event()
        if not _claim_pack_download(root / pet_id, cancel):
            return False
        operation = "正在更新" if is_update else "正在下载"
        self._cancels[pet_id] = cancel
        self._tasks[pet_id] = HdPackTaskState(
            phase="downloading",
            bytes_downloaded=0,
            bytes_total=entry.size_bytes,
            message=f"{operation} {entry.display_name} 高清资源包…",
            is_update=is_update,
        )
        self.stateChanged.emit()
        worker = threading.Thread(
            target=self._run_download,
            args=(entry, root, cancel),
            name=f"DesktopCompanionHdDownload-{pet_id}",
            daemon=True,
        )
        try:
            worker.start()
        except RuntimeError as error:
            _release_pack_download(root / pet_id, cancel)
            self._on_task_finished(pet_id, False, str(error), False, False)
            return False
        return True

    def _run_download(self, entry: HdPackEntry, root: Path, cancel: threading.Event) -> None:
        last_emitted = float("-inf")

        def on_progress(done: int, total: int | None) -> None:
            nonlocal last_emitted
            now = time.monotonic()
            if self._stopped:
                return
            if now - last_emitted >= 0.1 or (total is not None and 0 < total <= done):
                last_emitted = now
                self._taskProgress.emit(entry.pet_id, done, total)

        def on_phase(phase: str) -> None:
            if not self._stopped:
                self._taskPhase.emit(entry.pet_id, phase)

        def on_committed() -> None:
            _release_pack_download(root / entry.pet_id, cancel)
            self._on_task_finished(entry.pet_id, True, "", False, True)

        ok, error, cancelled = False, "", False
        try:
            file_access, verifier = self.file_access, self.install_verifier
            options = {}
            if self._install_pack is download_and_install_hd_pack:
                options = {"file_access": file_access, "defer_commit": file_access is not None and verifier is not None}
            result = self._install_pack(
                entry,
                root,
                progress_cb=on_progress,
                phase_cb=on_phase,
                cancel_event=cancel,
                **options,
            )
            if isinstance(result, PackInstallTransaction) and file_access is not None and verifier is not None:
                file_access.verify_install(result, lambda: verifier(entry.pet_id, "hd", result), cancel, on_committed)
                return
            ok = True
        except DownloadCancelledError:
            cancelled = True
        except Exception as exc:
            error = str(exc)
        finally:
            _release_pack_download(root / entry.pet_id, cancel)
        if not self._stopped:
            self._taskFinished.emit(entry.pet_id, ok, error, cancelled, False)

    def _on_task_progress(self, pet_id: str, done: int, total: int | None) -> None:
        if self._stopped:
            return
        current = self.task_for(pet_id)
        if current.phase != "downloading":
            return
        operation = "正在更新" if current.is_update else "正在下载"
        if total is not None and total > 0:
            pct = min(100, int(done * 100 / total))
            msg = f"{operation}：{pct}%（{format_size(done)} / {format_size(total)}）"
        else:
            msg = f"{operation}：{format_size(done)}"
        self._tasks[pet_id] = replace(current, bytes_downloaded=done, bytes_total=total, message=msg)
        # Keep stateChanged compatible with existing observers. The Hub can update just this row.
        self.progress_pet_id = pet_id
        try:
            self.stateChanged.emit()
        finally:
            self.progress_pet_id = None

    def _on_task_phase(self, pet_id: str, phase: str) -> None:
        if self._stopped:
            return
        if phase == "extracting" and self.task_for(pet_id).phase == "downloading":
            current = self.task_for(pet_id)
            self._tasks[pet_id] = replace(
                current, phase="extracting", message="校验通过，正在解压安装高清资源包…"
            )
            self.stateChanged.emit()

    def _on_task_finished(self, pet_id: str, ok: bool, error: str, cancelled: bool, verified: bool) -> None:
        cancel = self._cancels.pop(pet_id, None)
        if self._stopped:
            return
        if (ok or (cancel is not None and cancel.is_set())) and not self.is_installed(pet_id):
            ok, cancelled = False, True
        if ok:
            finished = HdPackTaskState(is_update=self.task_for(pet_id).is_update, install_verified=verified)
            self._tasks[pet_id] = finished
            self.stateChanged.emit()
            self.packInstalled.emit(pet_id)
            if self._tasks.get(pet_id) is finished:
                self._tasks.pop(pet_id, None)
            return
        if cancelled:
            self._tasks.pop(pet_id, None)
            self.stateChanged.emit()
            return
        self._logger.warning("HD pack install failed for %s: %s", pet_id, error)
        self._tasks[pet_id] = HdPackTaskState(
            phase="error", message=error or "下载高清资源包失败，请重试。"
        )
        self.stateChanged.emit()

    def cancel_download(self, pet_id: str) -> None:
        cancel = self._cancels.get(pet_id)
        if cancel is not None:
            cancel.set()

    def remove_pack(self, pet_id: str) -> bool:
        if self.storage_switch_in_progress() or not is_valid_pet_id(pet_id):
            return False
        self.cancel_download(pet_id)
        try:
            _remove_pet_pack(self.hd_root / pet_id, file_access=self.file_access)
        except OSError as error:
            self._logger.warning("Could not remove HD pack for %s: %s", pet_id, error)
            return False
        self.record_pack_removed(pet_id)
        return True

    def record_pack_removed(self, pet_id: str) -> None:
        self._tasks.pop(pet_id, None)
        self.stateChanged.emit()
        self.packRemoved.emit(pet_id)

    def shutdown(self) -> None:
        self._stopped = True
        for cancel in list(self._cancels.values()):
            cancel.set()

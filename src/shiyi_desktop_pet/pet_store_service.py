"""Client catalog, previews, and installation for the cloud pet store."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
import hashlib
import hmac
import json
import logging
import math
from pathlib import Path
import threading
import time
from typing import Any
import urllib.error
import urllib.parse
import urllib.request

from PySide6.QtCore import QByteArray, QBuffer, QIODevice, QObject, QSaveFile, Qt, Signal
from PySide6.QtGui import QColor, QImageReader

from ._animation_atlas import _QT_DECODE_LOCK
from ._catalog_signing import catalog_signature_required, verified_catalog
from ._pack_archive_io import (
    catalog_http_url, download_size, open_http, read_bounded, response_http_url,
    validate_http_url as _validate_http_url,
)
from ._pet_pack_files import _MANIFEST_NAME, is_valid_pet_id
from .hd_pack_service import (
    HdPackController, HdPackEntry, PackFileAccess, PackInstallTransaction, _claim_pack_download, _download_and_install_pet_pack,
    _PackController, _is_valid_sha256, _release_pack_download, _remove_pet_pack,
    installed_pack_size, pack_has_update, read_installed_pack_sha256,
)
from .large_install_gate import ConfirmLargeInstall, InstallRequest, confirm_install_request
from .product import PRODUCT_VERSION, resolve_server_url
from .ui.previews import PetPreview, PetPreviewStore
from .update_service import DownloadCancelledError, format_size


_LOGGER = logging.getLogger(__name__)
_TIER_LABELS = {"standard": "轻享", "hd": "原画", "uhd": "母带"}
_MAX_CATALOG_BYTES = 2 * 1024 * 1024
_MAX_PREVIEW_BYTES = 4 * 1024 * 1024
_MAX_PREVIEW_PIXELS = 4 * 1024 * 1024
_MAX_PREVIEW_SIDE = 4096


@dataclass(frozen=True, slots=True)
class CloudPackVariant:
    tier: str
    label: str = ""
    version: str = "1.0.0"
    fps: int = 24
    resolution: str = ""
    pixel_ratio: float = 1.0
    description: str = ""
    filename: str = ""
    download_url: str = ""
    sha256: str = ""
    size_bytes: int | None = None
    updated_at: str = ""
    expanded_size_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class CloudPetEntry:
    pet_id: str
    display_name: str
    description: str = ""
    tags: tuple[str, ...] = ()
    accent_color: str = ""
    preview_url: str = ""
    preview_sha256: str = ""
    sort_order: int = 0
    variants: dict[str, CloudPackVariant] = field(default_factory=dict)
    updated_at: str = ""


@dataclass(frozen=True, slots=True)
class PetStoreTaskState:
    phase: str = "idle"
    tier: str = ""
    bytes_downloaded: int = 0
    bytes_total: int | None = None
    message: str = ""
    is_update: bool = False
    install_verified: bool = False
    display_name: str = ""


def _text(value: object, default: str = "") -> str:
    return (value.strip() or default) if isinstance(value, str) else default


def _publication_time(value: str) -> datetime | None:
    try:
        published_at = datetime.fromisoformat(value)
    except ValueError:
        return None
    return published_at if published_at.tzinfo is not None else None


def _integer(value: Any, default: int) -> int:
    try:
        return int(value)
    except (OverflowError, TypeError, ValueError):
        return default


def _pixel_ratio(value: Any, default: float) -> float:
    try:
        ratio = float(value)
    except (OverflowError, TypeError, ValueError):
        return default
    return ratio if math.isfinite(ratio) and 1.0 <= ratio <= 4.0 else default


def _catalog_url(base: str, value: object) -> str:
    text = _text(value)
    if text and not text.startswith("//"):
        try:
            return catalog_http_url(base, text, pack_name="云端资源")
        except ValueError:
            pass
    return ""


def _parse_variant(tier: str, data: dict[str, Any], base: str) -> CloudPackVariant | None:
    url = _catalog_url(base, data.get("download_url"))
    if not url or _text(data.get("tier"), tier) != tier:
        return None
    return CloudPackVariant(
        tier=tier,
        label=_text(data.get("label"), _TIER_LABELS[tier]),
        version=_text(data.get("version"), "1.0.0"),
        fps=max(1, _integer(data.get("fps"), 60 if tier == "uhd" else 24)),
        resolution=_text(data.get("resolution")),
        pixel_ratio=_pixel_ratio(data.get("pixel_ratio"), 2.0 if tier in {"hd", "uhd"} else 1.0),
        description=_text(data.get("description")),
        filename=_text(data.get("filename")),
        download_url=url,
        sha256=_text(data.get("sha256")).lower(),
        size_bytes=download_size(data.get("size_bytes")),
        updated_at=_text(data.get("updated_at")),
        expanded_size_bytes=download_size(data.get("expanded_size_bytes")),
    )


def _parse_entry(data: dict[str, Any], base: str) -> CloudPetEntry | None:
    pet_id = _text(data.get("pet_id"))
    if not is_valid_pet_id(pet_id):
        return None
    variants = {}
    raw_variants = data.get("variants")
    if isinstance(raw_variants, dict):
        for tier in _TIER_LABELS:
            item = raw_variants.get(tier)
            if isinstance(item, dict):
                variant = _parse_variant(tier, item, base)
                if variant is not None:
                    variants[tier] = variant
    raw_tags = data.get("tags")
    return CloudPetEntry(
        pet_id=pet_id,
        display_name=_text(data.get("display_name"), pet_id),
        description=_text(data.get("description")),
        tags=tuple(filter(None, map(_text, raw_tags))) if isinstance(raw_tags, list) else (),
        accent_color=_text(data.get("accent_color")),
        preview_url=_catalog_url(base, data.get("preview_url")),
        preview_sha256=_text(data.get("preview_sha256")).lower(),
        sort_order=_integer(data.get("sort_order"), 0),
        variants=variants,
        updated_at=_text(data.get("updated_at")),
    )


def _request(url: str, accept: str) -> urllib.request.Request:
    return urllib.request.Request(
        _validate_http_url(url, pack_name="云端资源"), method="GET",
        headers={"Accept": accept, "User-Agent": f"DesktopCompanion/{PRODUCT_VERSION}"},
    )


def fetch_pet_store_catalog(
    server_url: str, *, timeout: float = 10, opener: Callable[..., Any] | None = None,
    public_keys: Mapping[str, str] | None = None, require_signature: bool | None = None,
) -> tuple[CloudPetEntry, ...]:
    base = _validate_http_url(server_url, pack_name="宠物商店").rstrip("/")
    request = _request(f"{base}/api/v1/pet-store", "application/json")
    try:
        with (opener or open_http)(request, timeout=timeout) as response:
            source = response_http_url(response, request.full_url)
            raw = read_bounded(response, _MAX_CATALOG_BYTES, label="宠物商店目录", error_type=RuntimeError)
    except urllib.error.HTTPError as error:
        raise RuntimeError(f"宠物商店服务器响应异常（HTTP {error.code}）。") from error
    except (TimeoutError, OSError) as error:
        raise RuntimeError("无法连接宠物商店，请检查网络并稍后重试。") from error

    payload = verified_catalog(
        raw, "pet-store", public_keys=public_keys, require_signature=catalog_signature_required(require_signature),
    )
    pets = payload.get("pets")
    if not isinstance(pets, list):
        raise RuntimeError("服务器返回了无效的宠物商店目录。")
    entries: dict[str, CloudPetEntry] = {}
    for item in pets:
        entry = _parse_entry(item, source) if isinstance(item, dict) else None
        if entry is not None:
            entries.setdefault(entry.pet_id, entry)
    return tuple(sorted(entries.values(), key=lambda entry: (entry.sort_order, entry.pet_id)))


def download_and_install_store_pack(
    pet_id: str,
    variant: CloudPackVariant,
    target_root: Path,
    *,
    progress_cb: Callable[[int, int | None], None] | None = None,
    phase_cb: Callable[[str], None] | None = None,
    cancel_event: threading.Event | None = None,
    timeout: float = 60,
    opener: Callable[..., Any] | None = None,
    file_access: PackFileAccess | None = None,
    defer_commit: bool = False,
) -> Path | PackInstallTransaction:
    if variant.tier not in _TIER_LABELS:
        raise ValueError(f"未知的宠物资源包版本：{variant.tier}")
    return _download_and_install_pet_pack(
        pet_id, variant.download_url, variant.sha256, variant.size_bytes, target_root,
        is_bundled=variant.tier in {"hd", "uhd"}, pack_name="宠物资源包",
        progress_cb=progress_cb, phase_cb=phase_cb, cancel_event=cancel_event,
        timeout=timeout, opener=opener, file_access=file_access, defer_commit=defer_commit,
        expanded_size_bytes=variant.expanded_size_bytes,
    )


def _preview_fingerprint(entry: CloudPetEntry) -> str:
    source = json.dumps((entry.pet_id, entry.preview_url, entry.preview_sha256,
                         entry.accent_color, "" if entry.preview_sha256 else entry.updated_at))
    return hashlib.sha256(source.encode("utf-8")).hexdigest()


def _decode_preview(entry: CloudPetEntry, data: bytes) -> PetPreview:
    if not data or len(data) > _MAX_PREVIEW_BYTES:
        raise ValueError("宠物预览图超出大小限制。")
    if entry.preview_sha256 and not hmac.compare_digest(hashlib.sha256(data).hexdigest(), entry.preview_sha256):
        raise ValueError("宠物预览图 SHA-256 校验失败。")

    buffer = QBuffer()
    buffer.setData(QByteArray(data))
    buffer.open(QIODevice.OpenModeFlag.ReadOnly)
    reader = QImageReader(buffer)
    if bytes(reader.format()).lower() not in {b"png", b"webp"}:
        raise ValueError("宠物预览图格式无效。")
    size = reader.size()
    width, height = size.width(), size.height()
    if not (0 < width <= _MAX_PREVIEW_SIDE and 0 < height <= _MAX_PREVIEW_SIDE
            and width * height <= _MAX_PREVIEW_PIXELS):
        raise ValueError("宠物预览图尺寸无效。")
    previews = PetPreviewStore()
    with _QT_DECODE_LOCK:
        image = reader.read()
    previews.capture(entry.pet_id, image)
    preview = previews.get(entry.pet_id)
    if preview is None:
        raise ValueError("无法解析宠物预览图。")
    accent = QColor(entry.accent_color)
    if accent.isValid():
        preview = replace(preview, color=accent.name())
    return preview


def _fetch_preview(entry: CloudPetEntry, cache_path: Path | None, fingerprint: str) -> PetPreview:
    stamp = fingerprint.encode("ascii")
    if cache_path is not None:
        try:
            with cache_path.open("rb") as file:
                if file.read(len(stamp)) == stamp:
                    return _decode_preview(entry, file.read(_MAX_PREVIEW_BYTES + 1))
        except (OSError, ValueError):
            pass
    request = _request(entry.preview_url, "image/png,image/webp")
    with open_http(request, timeout=10) as response:
        data = read_bounded(response, _MAX_PREVIEW_BYTES, label="宠物预览图")
    preview = _decode_preview(entry, data)
    if cache_path is not None:
        try:
            cache_path.parent.mkdir(parents=True, exist_ok=True)
        except OSError:
            return preview
        output = QSaveFile(str(cache_path))
        if output.open(QIODevice.OpenModeFlag.WriteOnly):
            if output.write(stamp + data) == len(stamp) + len(data):
                output.commit()
            else:
                output.cancelWriting()
    return preview


class PetStoreController(_PackController):
    """Queue store work off the Qt thread and publish its state on the Qt thread."""

    stateChanged = Signal()
    previewChanged = Signal(str)
    packInstalled = Signal(str, str)
    packRemoved = Signal(str, str)

    _catalogFinished = Signal(object, str)
    _previewFinished = Signal(str, str, object)
    _taskProgress = Signal(str, object, object)
    _taskPhase = Signal(str, str)
    _taskFinished = Signal(str, str, bool, str, bool, bool)

    def __init__(
        self,
        *,
        user_pets_root: Path,
        hd_root: Path,
        uhd_root: Path | None = None,
        server_url: str | None = None,
        preview_cache_dir: Path | None = None,
        logger: logging.Logger | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self.server_url = resolve_server_url(server_url)
        self.user_pets_root = Path(user_pets_root)
        self.file_access: PackFileAccess | None = None
        self.install_verifier: Callable[[str, str, PackInstallTransaction], None] | None = None
        self.storage_switch_in_progress: Callable[[], bool] = lambda: False
        self.confirm_large_install: ConfirmLargeInstall | None = None
        self.hd_root = Path(hd_root)
        self.uhd_root = Path(uhd_root) if uhd_root is not None else self.hd_root.parent / "uhd-packs"
        self.preview_cache_dir = Path(preview_cache_dir) if preview_cache_dir is not None else None
        self._logger = logger or _LOGGER
        self._catalog: tuple[CloudPetEntry, ...] = ()
        self._catalog_received_ns = 0
        self._hd_packs: HdPackController | None = None
        self.catalog_loading = False
        self.catalog_loaded = False
        self.catalog_error = ""
        self.tasks: dict[str, PetStoreTaskState] = {}
        self._cancels: dict[str, threading.Event] = {}
        self.progress_pet_id: str | None = None
        self._stopped = False
        self._previews: dict[str, tuple[str, PetPreview]] = {}
        self._preview_queue: deque[CloudPetEntry] = deque()
        self._preview_active: tuple[str, str] | None = None

        self._catalogFinished.connect(self._on_catalog_finished, Qt.ConnectionType.QueuedConnection)
        self._previewFinished.connect(self._on_preview_finished, Qt.ConnectionType.QueuedConnection)
        self._taskProgress.connect(self._on_task_progress, Qt.ConnectionType.QueuedConnection)
        self._taskPhase.connect(self._on_task_phase, Qt.ConnectionType.QueuedConnection)
        self._taskFinished.connect(self._on_task_finished, Qt.ConnectionType.QueuedConnection)

    def bind_hd_controller(self, hd: HdPackController) -> None:
        self._hd_packs = hd
        self._installed = hd._installed
        self.invalidate_installed_state()
        hd.entry_resolver = self.resolve_hd_entry

    @property
    def catalog(self) -> tuple[CloudPetEntry, ...]:
        if self._hd_packs is None:
            return self._catalog
        return tuple(self._resolve_store_entry(entry) for entry in self._catalog)

    @catalog.setter
    def catalog(self, entries: tuple[CloudPetEntry, ...]) -> None:
        self._catalog = entries
        self._catalog_received_ns = time.monotonic_ns()

    def _raw_entry_for(self, pet_id: str) -> CloudPetEntry | None:
        return self._entries_by_id.get(pet_id)

    def entry_for(self, pet_id: str) -> CloudPetEntry | None:
        entry = self._raw_entry_for(pet_id)
        return self._resolve_store_entry(entry) if entry is not None else None

    def _prefer_store_hd(self, legacy: HdPackEntry, variant: CloudPackVariant) -> bool:
        if not _is_valid_sha256(variant.sha256):
            return False
        path = urllib.parse.urlsplit(variant.download_url).path
        if not path.startswith("/downloads/hd-packs/"):
            return True
        if self._hd_packs is None:
            return False
        if not _is_valid_sha256(legacy.sha256):
            return True
        legacy_time = _publication_time(legacy.updated_at)
        store_time = _publication_time(variant.updated_at)
        if legacy_time is not None and store_time is not None and legacy_time != store_time:
            return store_time > legacy_time
        # The server records publication time to the second. Break ties by catalog arrival.
        return self._catalog_received_ns > self._hd_packs.catalog_received_ns

    def _resolve_store_entry(self, entry: CloudPetEntry) -> CloudPetEntry:
        variant = entry.variants.get("hd")
        if variant is None or self._hd_packs is None:
            return entry
        legacy = self._hd_packs.raw_entry_for(entry.pet_id)
        if legacy is None or not _is_valid_sha256(legacy.sha256) or self._prefer_store_hd(legacy, variant):
            return entry
        hd = replace(
            variant, version=legacy.version, fps=legacy.fps, resolution=legacy.resolution,
            pixel_ratio=legacy.pixel_ratio, description=legacy.description, filename=legacy.filename,
            download_url=legacy.download_url, sha256=legacy.sha256, size_bytes=legacy.size_bytes,
            updated_at=legacy.updated_at, expanded_size_bytes=legacy.expanded_size_bytes,
        )
        return replace(entry, variants={**entry.variants, "hd": hd})

    def resolve_hd_entry(self, legacy: HdPackEntry) -> HdPackEntry:
        """Resolve the HD publication shared by the store and the legacy catalog."""
        entry = self._raw_entry_for(legacy.pet_id)
        if entry is None:
            return legacy
        variant = entry.variants.get("hd")
        if variant is None or not self._prefer_store_hd(legacy, variant):
            return legacy
        return HdPackEntry(
            pet_id=legacy.pet_id, display_name=entry.display_name, version=variant.version,
            fps=variant.fps, resolution=variant.resolution, pixel_ratio=variant.pixel_ratio,
            description=variant.description, filename=variant.filename, download_url=variant.download_url,
            sha256=variant.sha256, size_bytes=variant.size_bytes, updated_at=variant.updated_at,
            expanded_size_bytes=variant.expanded_size_bytes,
        )

    def task_for(self, pet_id: str) -> PetStoreTaskState:
        return self.tasks.get(pet_id, PetStoreTaskState())

    def active_pet_ids(self) -> tuple[str, ...]:
        return tuple(pid for pid, task in self.tasks.items() if task.phase in {"downloading", "extracting"})

    def refresh_catalog(self, *, silent: bool = False) -> bool:
        if self._stopped or self.catalog_loading:
            return False
        self.catalog_loading = True
        if not silent:
            self.catalog_error = ""
        self.stateChanged.emit()
        try:
            threading.Thread(target=self._run_catalog_fetch,
                             name="DesktopCompanionPetStoreCatalog", daemon=True).start()
        except RuntimeError as error:
            self._on_catalog_finished(None, str(error))
            return False
        return True

    def _run_catalog_fetch(self) -> None:
        entries, error = None, ""
        try:
            entries = fetch_pet_store_catalog(self.server_url)
        except Exception as exc:
            error = str(exc)
        if not self._stopped:
            self._catalogFinished.emit(entries, error)

    def _on_catalog_finished(self, entries: tuple[CloudPetEntry, ...] | None, error: str) -> None:
        if self._stopped:
            return
        self.catalog_loading = False
        if entries is not None:
            self.catalog = entries
            self.catalog_loaded = True
            self.catalog_error = ""
            self._previews = {
                entry.pet_id: self._previews[entry.pet_id] for entry in entries
                if entry.pet_id in self._previews
                and self._previews[entry.pet_id][0] == _preview_fingerprint(entry)
            }
            self._queue_previews()
        else:
            self._logger.warning("Pet store catalog fetch failed: %s", error)
            self.catalog_error = error or "无法获取宠物商店目录。"
        self.stateChanged.emit()

    def preview_for(self, pet_id: str) -> PetPreview | None:
        cached = self._previews.get(pet_id)
        return cached[1] if cached is not None else None

    def _needs_preview(self, entry: CloudPetEntry) -> bool:
        return bool(entry.preview_url and entry.pet_id not in self._previews and not any(
            self.is_installed(entry.pet_id, tier) for tier in _TIER_LABELS
        ))

    def _queue_previews(self) -> None:
        if self._stopped:
            return
        self._preview_queue = deque(
            entry for entry in self._catalog if self._needs_preview(entry)
            and (entry.pet_id, _preview_fingerprint(entry)) != self._preview_active
        )
        self._start_next_preview()

    def _start_next_preview(self) -> None:
        while not self._stopped and self._preview_active is None and self._preview_queue:
            entry = self._preview_queue.popleft()
            if not self._needs_preview(entry):
                continue
            fingerprint = _preview_fingerprint(entry)
            self._preview_active = (entry.pet_id, fingerprint)
            try:
                threading.Thread(target=self._run_preview_fetch, args=(entry, fingerprint),
                                 name="DesktopCompanionPetStorePreview", daemon=True).start()
            except RuntimeError as error:
                self._preview_active = None
                self.catalog_error = str(error) or "无法加载宠物预览，请刷新重试。"
                self._logger.warning("Could not start store preview: %s", error)
                self.stateChanged.emit()
            return

    def _run_preview_fetch(self, entry: CloudPetEntry, fingerprint: str) -> None:
        path = None
        if self.preview_cache_dir is not None:
            name = hashlib.sha256(entry.pet_id.encode("utf-8")).hexdigest()
            path = self.preview_cache_dir / f"{name}.img"
        preview = None
        try:
            preview = _fetch_preview(entry, path, fingerprint)
        except Exception as error:
            self._logger.debug("Could not load store pet preview for %s: %s", entry.pet_id, error)
        if not self._stopped:
            self._previewFinished.emit(entry.pet_id, fingerprint, preview)

    def _on_preview_finished(self, pet_id: str, fingerprint: str, preview: PetPreview | None) -> None:
        if self._stopped:
            return
        if self._preview_active is not None and self._preview_active != (pet_id, fingerprint):
            return
        self._preview_active = None
        entry = self.entry_for(pet_id)
        if preview is not None and entry is not None and fingerprint == _preview_fingerprint(entry):
            self._previews[pet_id] = (fingerprint, preview)
            self.previewChanged.emit(pet_id)
        self._start_next_preview()

    def _root_for(self, tier: str) -> Path | None:
        if tier == "standard":
            return self.user_pets_root
        if tier == "hd":
            return self.hd_root
        if tier == "uhd":
            return self.uhd_root
        return None

    @property
    def is_busy(self) -> bool:
        return bool(self._cancels)

    def set_storage_roots(
        self,
        user_pets_root: Path,
        hd_root: Path | None,
        uhd_root: Path | None,
    ) -> None:
        self.user_pets_root = Path(user_pets_root)
        self.hd_root = Path(hd_root) if hd_root is not None else None
        self.uhd_root = Path(uhd_root) if uhd_root is not None else None
        self.invalidate_installed_state()
        self._queue_previews()
        self.stateChanged.emit()

    def _installed_path(self, pet_id: str, tier: str) -> Path | None:
        root = self._root_for(tier)
        if root is not None and is_valid_pet_id(pet_id):
            target = root / pet_id
            if self._installed.available(target, _MANIFEST_NAME):
                return target
        return None

    def is_installed(self, pet_id: str, tier: str = "standard") -> bool:
        return self._installed_path(pet_id, tier) is not None

    def is_standard_installed(self, pet_id: str) -> bool:
        return self.is_installed(pet_id, "standard")

    def is_hd_installed(self, pet_id: str) -> bool:
        return self.is_installed(pet_id, "hd")

    def is_uhd_installed(self, pet_id: str) -> bool:
        return self.is_installed(pet_id, "uhd")

    def installed_sha256(self, pet_id: str, tier: str = "standard") -> str:
        return self._installed.sha256(self._installed_path(pet_id, tier))

    def has_update(self, pet_id: str, tier: str = "standard") -> bool:
        entry = self.entry_for(pet_id)
        variant = entry.variants.get(tier) if entry is not None else None
        return variant is not None and self._installed.has_update(self._installed_path(pet_id, tier), variant.sha256)

    def has_any_update(self, pet_id: str) -> bool:
        return (
            self.has_update(pet_id, "standard")
            or self.has_update(pet_id, "hd")
            or self.has_update(pet_id, "uhd")
        )

    def updatable_pet_ids(self) -> tuple[str, ...]:
        return tuple(entry.pet_id for entry in self.catalog if self.has_any_update(entry.pet_id))

    def installed_size_bytes(self, pet_id: str, tier: str = "standard") -> int:
        return self._installed.size(self._installed_path(pet_id, tier))

    def download_variant(self, pet_id: str, tier: str) -> bool:
        def resolve() -> InstallRequest[tuple[str, CloudPackVariant]] | None:
            if self._stopped or self.storage_switch_in_progress() or pet_id in self._cancels:
                return None
            root = self._root_for(tier)
            entry = self.entry_for(pet_id)
            if root is None or entry is None or (variant := entry.variants.get(tier)) is None:
                return None
            installed = self._installed.available(root / pet_id, _MANIFEST_NAME, fresh=True)
            return InstallRequest(root, (entry.display_name, variant), variant.size_bytes, installed)

        request = confirm_install_request(
            resolve, self.confirm_large_install, lambda: self.download_variant(pet_id, tier),
        )
        if request is None:
            return False
        root, (display_name, variant), is_update = request.root, request.entry, request.is_update
        cancel = threading.Event()
        if not _claim_pack_download(root / pet_id, cancel):
            return False
        operation = "正在更新" if is_update else "正在下载"
        self._cancels[pet_id] = cancel
        self.tasks[pet_id] = PetStoreTaskState(
            phase="downloading", tier=tier, bytes_total=variant.size_bytes, display_name=display_name,
            message=f"{operation} {display_name} {variant.label}…", is_update=is_update,
        )
        self.stateChanged.emit()
        worker = threading.Thread(target=self._run_download, args=(pet_id, variant, root, cancel),
                                  name=f"DesktopCompanionPetStoreDownload-{pet_id}", daemon=True)
        try:
            worker.start()
        except RuntimeError as error:
            _release_pack_download(root / pet_id, cancel)
            self._on_task_finished(pet_id, tier, False, str(error), False, False)
            return False
        return True

    def _run_download(self, pet_id: str, variant: CloudPackVariant, root: Path, cancel: threading.Event) -> None:
        last_done = 0
        last_update = 0.0
        progress = (0, variant.size_bytes)

        def on_progress(done: int, total: int | None) -> None:
            nonlocal last_done, last_update, progress
            progress = done, total
            now = time.monotonic()
            if not self._stopped and (now - last_update >= 0.1 or (total is not None and 0 < total <= done)):
                last_done = done
                last_update = now
                self._taskProgress.emit(pet_id, done, total)

        def on_phase(phase: str) -> None:
            if not self._stopped:
                if progress[0] != last_done:
                    self._taskProgress.emit(pet_id, *progress)
                self._taskPhase.emit(pet_id, phase)

        def on_committed() -> None:
            _release_pack_download(root / pet_id, cancel)
            self._on_task_finished(pet_id, variant.tier, True, "", False, True)

        ok, error, cancelled = False, "", False
        try:
            file_access, verifier = self.file_access, self.install_verifier
            result = download_and_install_store_pack(
                pet_id, variant, root, progress_cb=on_progress, phase_cb=on_phase,
                cancel_event=cancel, file_access=file_access,
                defer_commit=file_access is not None and verifier is not None,
            )
            if isinstance(result, PackInstallTransaction) and file_access is not None and verifier is not None:
                file_access.verify_install(result, lambda: verifier(pet_id, variant.tier, result), cancel, on_committed)
                return
            ok = True
        except DownloadCancelledError:
            cancelled = True
        except Exception as exc:
            error = str(exc)
        finally:
            _release_pack_download(root / pet_id, cancel)
        if not self._stopped:
            self._taskFinished.emit(pet_id, variant.tier, ok, error, cancelled, False)

    def _on_task_progress(self, pet_id: str, done: int, total: int | None) -> None:
        if self._stopped or pet_id not in self._cancels or self.tasks[pet_id].phase != "downloading":
            return
        current = self.tasks[pet_id]
        operation = "正在更新" if current.is_update else "正在下载"
        progress = f"{format_size(done)} / {format_size(total)}" if total is not None and total > 0 else format_size(done)
        self.tasks[pet_id] = replace(current, bytes_downloaded=done,
                                     bytes_total=total, message=f"{operation}：{progress}")
        # Keep stateChanged compatible with existing observers. The Hub can update just this row.
        self.progress_pet_id = pet_id
        try:
            self.stateChanged.emit()
        finally:
            self.progress_pet_id = None

    def _on_task_phase(self, pet_id: str, phase: str) -> None:
        if (not self._stopped and pet_id in self._cancels
                and self.tasks[pet_id].phase == "downloading" and phase == "extracting"):
            self.tasks[pet_id] = replace(self.tasks[pet_id], phase=phase, message="校验通过，正在解压安装…")
            self.stateChanged.emit()

    def _on_task_finished(self, pet_id: str, tier: str, ok: bool, error: str, cancelled: bool, verified: bool) -> None:
        self.invalidate_installed_state()
        cancel = self._cancels.pop(pet_id, None)
        if self._stopped:
            return
        if (ok or (cancel is not None and cancel.is_set())) and not self.is_installed(pet_id, tier):
            ok, cancelled = False, True
        if ok:
            finished = PetStoreTaskState(is_update=self.task_for(pet_id).is_update, install_verified=verified)
            self.tasks[pet_id] = finished
            self.stateChanged.emit()
            self.packInstalled.emit(pet_id, tier)
            if self.tasks.get(pet_id) is finished:
                self.tasks.pop(pet_id, None)
            return
        if cancelled:
            if self.task_for(pet_id).phase != "error":
                self.tasks.pop(pet_id, None)
        else:
            self._logger.warning("Pet store install failed for %s (%s): %s", pet_id, tier, error)
            self.tasks[pet_id] = PetStoreTaskState(
                phase="error", tier=tier, message=error or "下载宠物资源包失败，请重试。",
            )
        self.stateChanged.emit()

    def cancel_download(self, pet_id: str, tier: str | None = None) -> None:
        if tier is not None and self.task_for(pet_id).tier != tier:
            return
        cancel = self._cancels.get(pet_id)
        if cancel is not None:
            cancel.set()

    def remove_variant(self, pet_id: str, tier: str) -> bool:
        if self.storage_switch_in_progress():
            return False
        root = self._root_for(tier)
        if self._stopped or root is None or not is_valid_pet_id(pet_id):
            return False
        task = self.task_for(pet_id)
        active = pet_id in self._cancels and task.tier == tier
        if active:
            self.cancel_download(pet_id)
        try:
            removed = _remove_pet_pack(root / pet_id, file_access=self.file_access)
        except (OSError, ValueError) as error:
            self._logger.warning("Could not remove store pack for %s (%s): %s", pet_id, tier, error)
            if pet_id not in self._cancels or active:
                self.tasks[pet_id] = PetStoreTaskState(phase="error", tier=tier, message=f"删除资源包失败：{error}")
            self.stateChanged.emit()
            return False
        if removed:
            self.record_variant_removed(pet_id, tier)
        return removed or active

    def record_variant_removed(self, pet_id: str, tier: str) -> None:
        self.invalidate_installed_state()
        entry = self._raw_entry_for(pet_id)
        if (entry is not None and self._needs_preview(entry)
                and (pet_id, _preview_fingerprint(entry)) != self._preview_active and entry not in self._preview_queue):
            self._preview_queue.append(entry)
            self._start_next_preview()
        if pet_id not in self._cancels and self.task_for(pet_id).tier == tier:
            self.tasks.pop(pet_id, None)
        self.stateChanged.emit()
        self.packRemoved.emit(pet_id, tier)

    def remove_pet(self, pet_id: str) -> bool:
        if self.storage_switch_in_progress():
            return False
        active_tier = self.task_for(pet_id).tier if pet_id in self._cancels else ""
        self.invalidate_installed_state()
        installed = [tier for tier in ("uhd", "hd", "standard")
                     if tier == active_tier or self.is_installed(pet_id, tier)]
        removed = [self.remove_variant(pet_id, tier) for tier in installed]
        return bool(removed) and all(removed)

    def shutdown(self) -> None:
        self._stopped = True
        self._preview_queue.clear()
        for cancel in self._cancels.values():
            cancel.set()

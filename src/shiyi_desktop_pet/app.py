"""Executable composition root for the standalone Shiyi desktop pet."""

from __future__ import annotations

from collections.abc import Callable, Iterator
from contextlib import AbstractContextManager, contextmanager, nullcontext
from contextvars import Context, copy_context
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from functools import partial
import gc
import logging
import os
from pathlib import Path
from random import Random
import shutil
import subprocess
import sys
from threading import Event, Thread
from time import monotonic, time_ns
from types import FunctionType
from uuid import uuid4

from PySide6.QtCore import QElapsedTimer, QEventLoop, QMetaObject, QObject, QPoint, QPointF, QStandardPaths, QThread, QTimer, Qt, QUrl
from PySide6.QtGui import QCursor, QDesktopServices, QGuiApplication, QImage
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from ._animation_atlas import AtlasFrameError
from ._pack_archive_io import checked_directory, inspect_pack_recovery_artifacts
from .addon_pack import ADDON_MANIFEST_NAME, discover_pet_addon_dirs, is_valid_addon_id
from ._pet_pack_files import _MANIFEST_NAME, is_valid_pet_id
from .ai_conversation import AIConversationService
from .animation_catalog import AnimationCatalog
from .app_cli import (
    _default_data_root,
    _default_preview_cache_dir,
    _default_settings_store,
    _default_startup_manager,
    _write_stdout,
    parse_args,
    run_application,
    run_self_test,
)
from .audio_arbitration import MusicOwner, SfxArbitrator, VoiceArbitrator
from .audio_player import ActionAudioPlayer, path_in_pack
from .autoplay import AutoplayBucketScheduler
from .feedback_service import FeedbackController
from .frame_scheduler import FrameScheduler
from .gaze import cursor_angle
from .hd_pack_service import (
    HdPackController, PackFileAccess, PackFileChange, PackInstallTransaction, cleanup_previous_packs,
    PackRemovalCheck, _RemovalRecoveryRequired, quarantine_pack_directories,
)
from .hit_zones import BodyHit
from .instance_pack_reload import (
    ReloadPlan, ReloadPreparationStale, ReloadUnavailable, commit_reload, prepare_reload, rollback_reload,
    merge_reload_settings, reload_inputs,
)
from .instance_router import DigitIntent, InputSnapshot, InstanceRouter
from .keyboard_hook import LowLevelKeyboardHook
from .large_install_gate import DEFAULT_LARGE_INSTALL_BYTES, DeferredInstall, is_c_drive
from .llm_provider import LLMProvider, OpenAICompatibleProvider
from .menu_controller import MenuCommand
from .modular_pack_service import AddonPackController, MusicPackController, cleanup_modular_pack_staging
from .music_controller import MusicController
from .music_pack import UserMusicLibrary, load_available_music_library_async
from .pet_instance import _PreparedPet, PetInstance, PlaybackTransaction
from .persona import PetPersonaDefinition, parse_persona, resolve_persona
from .pet_presentation import HoverSnapshot, ScreenPlacement, restore_window_position
from .pet_registry import PetDefinition, PetLoadIssue, PetRegistry, PetRegistrySnapshot
from .pet_store_service import PetStoreController
from .storage_service import (
    StorageMigrationController,
    StorageResolution,
    StorageUsage,
    StorageUsageCache,
    format_storage_size,
    resolve_pack_storage,
    validate_target_storage_dir,
)
from .wallpaper_service import (
    VerifiedWallpaper,
    WallpaperCatalog,
    WallpaperDownloadController,
)
from .wallpaper_sync import WallpaperSyncController
from .windows_wallpaper import DesktopWallpaperBackend
from .pet_window import PetWindow
from .product import DEFAULT_PET_ID, LOG_FILENAME, PRODUCT_NAME, PRODUCT_VERSION, SETTINGS_DIRECTORY
from .async_preloader import DecodeBudgetBusy
from .render_resources import DirectoryReadUnavailable, RenderCapacity, SharedRenderResources, is_render_budget_error
from .resource_locator import resource_root
from .secret_store import SecretStore, create_default_secret_store
from .settings import (AppSettings, InstanceSettings, PetOverrides, SettingsConflictError, SettingsStore, VALID_UI_THEMES, clamp_scale_percent,
                       VALID_VIDEO_DECODE_MODES, is_valid_instance_id, validate_ai_settings)
from .settings_writer import SettingsWriter
from .single_instance import SingleInstanceGuard
from .speech_bubble import prewarm_subtitle_font, prewarm_voice_subtitles
from .startup import StartupManager
from .tray_controller import TrayController
from .tuning_controller import AppSettingsController
from .ui.coordinator import CompanionUIManager
from .ui.previews import PetPreviewStore, PreparedPreview, _PendingPreview, prepare_pending_preview
from .ui.slim_tray_menu import SlimTrayMenu
from .update_service import ReleaseManifest, UpdateController, cleanup_update_artifacts
from .voice_player import VoicePlayer
from .voice_envelope import release_speech_envelopes


_LOGGER = logging.getLogger(__name__)


class _SpawnCapacityError(ValueError):
    """A valid saved instance may be restored later when resources become available."""


class _SpawnPreparationInvalidated(ValueError):
    """The requested instance no longer matches the prepared opening."""


class _PrimaryAttribute:
    """Bind the legacy API (including writable test seams) to the primary pet."""

    def __init__(self, name: str):
        self.name = name

    def __get__(self, host, owner=None):
        if host is None:
            return getattr(PetInstance, self.name, self)
        if "instance_router" not in vars(host):
            # Also support standalone runtime methods on partially constructed facades.
            if self.name in vars(host):
                return vars(host)[self.name]
            method = getattr(PetInstance, self.name)
            return method.__get__(host, owner)
        pet = host.primary_instance
        if pet is None:
            raise AttributeError(self.name)
        return getattr(pet, self.name)

    def __set__(self, host, value):
        if "instance_router" not in vars(host):
            vars(host)[self.name] = value
        else:
            setattr(host.primary_instance, self.name, value)


def _forward_primary_runtime(cls):
    fields = (
        "instance_id generation window catalog behavior timeline multiform form_autoplay voice gaze_smoother wander_planner "
        "scale_percent menu_controller animation_timer gaze_timer wander_timer autonomous_timer _audio_warmup "
        "_audio_player _rng _started _in_playback_tick _visual_suspended _playback _motion _presentation _preloader _playback_token "
        "_pending_transaction _opening_surface _stream_request _active_strip_action _strip_coverage "
        "_last_resident_form _animation_deadline _default_idle_frame _paused_idle_frame "
        "_preview_scale_percent _preview_scale_anchor _pet_icon _body_menu _voice_form _pending_audio "
        "_sounding_action _runtime_hold_until_ms _runtime_repeat_remaining _runtime_step_hold_ms"
    ).split()
    for name, member in vars(PetInstance).items():
        if not name.startswith("__") and isinstance(member, (FunctionType, staticmethod, property)):
            fields.append(name)
    host_owned = {"music", "ui", "_shut_down"}
    for name in fields:
        if name not in vars(cls) and name not in host_owned:
            setattr(cls, name, _PrimaryAttribute(name))
    return cls


@_forward_primary_runtime
class DesktopPetApplication:
    """Own Qt UI, behavior timers, input hook, persistence, and cleanup."""

    def __init__(
        self,
        qapp: QApplication,
        *,
        settings_store: SettingsStore,
        startup_manager: StartupManager,
        catalog_factory: Callable[[], AnimationCatalog] | None = None,
        catalog_loader: Callable[[PetDefinition], AnimationCatalog] | None = None,
        hook_factory: Callable[..., object] = LowLevelKeyboardHook,
        tray_factory: Callable[..., object] = TrayController,
        random: Random | None = None,
        logger: logging.Logger | None = None,
        window_factory: Callable[[AnimationCatalog], PetWindow] = PetWindow,
        about_dialog: Callable[[object, str, str], object] = QMessageBox.about,
        qa_window: bool = False,
        pet_registry: PetRegistry | None = None,
        open_pet_directory: Callable[[Path], object] | None = None,
        audio_player: ActionAudioPlayer | None = None,
        voice_player: VoicePlayer | None = None,
        initial_pet_id: str | None = None,
        preview_cache_dir: Path | None = None,
        update_controller: UpdateController | None = None,
        feedback_controller: FeedbackController | None = None,
        hd_pack_controller: HdPackController | None = None,
        pet_store_controller: PetStoreController | None = None,
        addon_pack_controller: AddonPackController | None = None,
        music_pack_controller: MusicPackController | None = None,
        wallpaper_backend: DesktopWallpaperBackend | None = None,
        wallpaper_sync_root: Path | None = None,
        server_url: str | None = None,
        auto_check_updates: bool | None = None,
        secret_store: SecretStore | None = None,
        ai_provider_factory: Callable[[str, str], LLMProvider] | None = None,
        large_install_threshold_bytes: int = DEFAULT_LARGE_INSTALL_BYTES,
    ) -> None:
        self._host_root = QObject()
        self._snapshot_cursor: QPoint | None = None
        self._last_input_snapshot: InputSnapshot | None = None
        self._poll_cursor: QPoint | None = None
        self._poll_time_ms = 0
        self._snapshot_timer = QTimer(self._host_root)
        self._snapshot_timer.setSingleShot(True)
        self._snapshot_timer.timeout.connect(self._flush_input_snapshot)
        self.instance_router = InstanceRouter()
        self._starting_instances: set[str] = set()
        self._reload_idles: frozenset[PetInstance] = frozenset()
        self._retiring_instances: set[PetInstance] = set()
        self._retirement_timer = QTimer(self._host_root)
        self._retirement_timer.setInterval(100)
        self._retirement_timer.timeout.connect(self._poll_retirements)
        self._startup_loops: set[QEventLoop] = set()
        self._shut_down = False
        self._shutdown_complete = False
        self._shutdown_running = False
        self._shutdown_done: set[str] = set()
        self._shutdown_pending: set[str] = set()
        self._large_install_threshold_bytes = large_install_threshold_bytes
        self._large_install_prompt_open = False
        self._install_after_storage_switch: tuple[Path, Callable[[], object]] | None = None
        self.render_resources = SharedRenderResources()
        self._host_started = False
        self._window_factory = window_factory
        self._qa_window = qa_window
        self.qapp = qapp
        self.logger = logger or _LOGGER
        self.secret_store = secret_store if secret_store is not None else create_default_secret_store()
        self.settings_store = settings_store
        self.startup_manager = startup_manager
        self._settings = (settings_store.load(defer_pet_validation=True)
                          if isinstance(settings_store, SettingsStore) else settings_store.load())
        self._settings_generation = 0
        self._queued_generation = self._saved_generation = 0
        self._settings_conflict = False
        self._catalog_loader = catalog_loader or AnimationCatalog.load_definition
        roaming_data_dir = _default_data_root("APPDATA") / SETTINGS_DIRECTORY
        local_data_dir = _default_data_root("LOCALAPPDATA") / SETTINGS_DIRECTORY
        self._default_storage_root = roaming_data_dir
        self._local_data_dir = local_data_dir
        self._storage_resolution = resolve_pack_storage(
            self._settings.pack_storage_dir,
            roaming_data_dir,
            forbidden_roots=self._forbidden_storage_roots(),
        )
        active_storage_root = self._storage_resolution.active_root
        hd_root = (
            hd_pack_controller.hd_root
            if hd_pack_controller is not None
            else (getattr(pet_registry, "hd_root", None)
                  or getattr(pet_store_controller, "hd_root", None) or active_storage_root / "hd-packs")
        )
        uhd_root = (
            getattr(pet_registry, "uhd_root", None)
            or getattr(pet_store_controller, "uhd_root", None)
            or active_storage_root / "uhd-packs"
        )
        user_pets_root = (
            getattr(pet_registry, "user_root", None)
            or getattr(pet_store_controller, "user_pets_root", None) or active_storage_root / "pets"
        )
        addon_root = (
            addon_pack_controller.addon_root
            if addon_pack_controller is not None
            else (getattr(pet_registry, "addon_root", None) or active_storage_root / "addon-packs")
        )
        music_packs_root = (
            music_pack_controller.music_packs_root
            if music_pack_controller is not None
            else active_storage_root / "music-packs"
        )
        standard_profile = getattr(sys, "frozen", False) or (
            isinstance(settings_store, SettingsStore) and settings_store.path == roaming_data_dir / "settings.ini"
        )
        install_settings = settings_store.read_install_state() if isinstance(settings_store, SettingsStore) else None

        def recover_installs() -> frozenset[Path]:
            blocked = cleanup_modular_pack_staging(
                addon_root, music_packs_root, settings=install_settings, remove_temp=standard_profile,
            )
            for root in dict.fromkeys((hd_root, uhd_root, user_pets_root)):
                blocked |= cleanup_previous_packs(root, settings=install_settings)
            return blocked

        self._pack_recovery_pending = self._startup_media(recover_installs)
        self._music_executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="MusicCatalog")
        self._music_scan: Future | None = None
        startup_music = load_available_music_library_async(
            self._music_executor, music_packs_root, excluded_directories=self._pack_recovery_pending,
        )
        if pet_registry is None:
            if (preview_cache_dir is None and isinstance(settings_store, SettingsStore)
                    and settings_store.path == roaming_data_dir / "settings.ini"):
                preview_cache_dir = _default_preview_cache_dir()
            pet_registry = PetRegistry(
                resource_root() / "pets", user_pets_root,
                validator=self._catalog_loader if preview_cache_dir is None else catalog_loader,
                preview_cache_dir=preview_cache_dir, logger=self.logger,
                hd_root=hd_root,
                hd_enabled_supplier=lambda: self._settings.hd_pack_pets,
                uhd_root=uhd_root,
                uhd_enabled_supplier=lambda: self._settings.uhd_pack_pets,
                addon_root=addon_root,
            )
        self.pet_registry = pet_registry
        if isinstance(pet_registry, PetRegistry):
            pet_registry.render_resources = self.render_resources
        self._clock = QElapsedTimer()
        self._clock.start()
        self._frame_scheduler = FrameScheduler(self._host_root, now_ns=self._clock.nsecsElapsed)
        rng = random or Random()
        primary = None
        migrate_primary = False
        if self._settings.active_instances or initial_pet_id:
            primary_id = self._settings.primary_instance_id or "main"
            requested = initial_pet_id or self._settings.pet_id
            placement = self._settings.instances.get(primary_id) or InstanceSettings(primary_id, requested)
            primary = PetInstance(self, primary_id, requested, rng, placement=placement)
            self._pet_snapshot, selected_pet, prepared = self._prepare_startup_pet(primary, placement, catalog_factory)
            if selected_pet is None:
                primary.deleteLater()
                primary = None
        else:
            self._pet_snapshot, _, _ = self._startup_media(
                lambda: self._scan_pets(DEFAULT_PET_ID), prime_gui=prewarm_subtitle_font,
            )
        if primary is not None:
            self.instance_router.register(primary)
            if selected_pet.pet_id != requested:
                if self._scan_missed_pet(self._pet_snapshot, requested):
                    primary.deferred_pet_id = requested
                else:
                    primary.migrated_missing_pet_id = requested
                    migrate_primary = True
            saved_pet_id = primary.deferred_pet_id or selected_pet.pet_id
            primary.requested_pet_id = saved_pet_id
            if placement.pet_id != saved_pet_id:
                placement = replace(placement, pet_id=saved_pet_id, form_id="")
            self._settings = replace(
                self._settings, instances={**self._settings.instances, primary_id: placement},
                active_instances=self._settings.active_instances or (primary_id,), primary_instance_id=primary_id,
            )
            if self._pet_snapshot.previews.get(selected_pet.pet_id) is None:
                self._pet_snapshot.previews.capture(selected_pet.pet_id, prepared.icon)
        if isinstance(settings_store, SettingsStore):
            settings_store.pet_snapshot = self._pet_snapshot
        self._open_pet_directory = open_pet_directory or (
            lambda path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        )
        self._session_hover_digits_enabled = self._settings.hover_digits_enabled
        self._hook_started = False
        self._hook_available = True
        self._hook_notification_shown = False
        self._about_dialog = about_dialog
        self._settings_save_timer = QTimer(self._host_root)
        self._settings_save_timer.setSingleShot(True)
        self._settings_save_timer.setInterval(300)
        self._settings_save_timer.timeout.connect(self._queue_settings)
        self._settings_writer = None
        if isinstance(settings_store, SettingsStore):
            self._settings_writer = SettingsWriter(settings_store, self._host_root)
            self._settings_writer.completed.connect(self._settings_written)
        music_root = (
            self.settings_store.path.parent / "music"
            if isinstance(self.settings_store, SettingsStore)
            else roaming_data_dir / "music"
        )
        self.music = MusicController(
            UserMusicLibrary(music_root),
            self._host_root,
            builtin_tracks=startup_music.result() if startup_music.done() else self._startup_media(startup_music.result),
            import_context_is_current=self._music_import_current,
            rng=rng,
            logger=self.logger,
        )
        self.music.configure(
            sound_enabled=self._settings.sound_enabled,
            form_music_mode=self._settings.form_music_mode,
        )
        self.music.set_form_track_continue_predicate(
            lambda owner: (
                self._instance_generation_is_current(owner.instance_id, owner.generation)
                and not self._settings.auto_form_switch_enabled
            ),
            owner_aware=True,
        )
        self.music.formTrackFinished.connect(self._form_track_finished)
        self.music.formOwnershipLost.connect(self._form_track_failed)
        self.music.importFinished.connect(self._music_import_finished)
        self.music.stateChanged.connect(self._music_state_changed)
        self.voice_arbitrator = VoiceArbitrator(
            self._host_root, player=voice_player, now_ms=lambda: self._now_ms(),
            is_current=self._instance_generation_is_current,
        )
        self.ai_conversation = AIConversationService(
            self._host_root, settings_supplier=lambda: self._settings,
            provider_factory=ai_provider_factory or (
                lambda provider_id, url: OpenAICompatibleProvider(provider_id, url, self.secret_store)
            ),
            resolve_persona=self.ai_persona, lookup_instance=self.instance_router.get,
        )
        self.sfx_arbitrator = SfxArbitrator(self._host_root, is_current=self._instance_generation_is_current)
        self.voice_arbitrator.activityChanged.connect(self._sync_music_ducking)
        self.sfx_arbitrator.activityChanged.connect(self._sync_music_ducking)
        self._voice_files = PackFileAccess(self._host_root, release=self._release_pack_media)
        self._pack_changes: set[PackFileChange] = set()
        self._quarantined_changes: set[PackFileChange] = set()
        self._retrying_pack_recovery = False
        self._voice_files.changeFinished.connect(self._pack_change_finished)
        self._voice_files.recoveryRequired.connect(self._block_unresolved_install, Qt.ConnectionType.QueuedConnection)
        self._screens = ScreenPlacement(qapp, lambda point: QGuiApplication.screenAt(point))
        if primary is not None:
            primary.bind(selected_pet, prepared, window_factory, qa_window=qa_window, audio_player=audio_player)
        self.tuning = AppSettingsController(self)
        if standard_profile:
            def cleanup_root(root: Path) -> Path | None:
                return None if any(directory.is_relative_to(root) for directory in self._pack_recovery_pending) else root

            cleanup = partial(
                cleanup_update_artifacts,
                local_data_dir / "updates", hd_packs_dir=cleanup_root(hd_root), uhd_packs_dir=cleanup_root(uhd_root),
                user_pets_dir=cleanup_root(user_pets_root), before_ns=time_ns(),
            )
            try:
                Thread(target=cleanup, name="DesktopCompanionUpdateCleanup", daemon=True).start()
            except RuntimeError:
                self.logger.exception("Could not schedule update cleanup")
        self.updater = update_controller or UpdateController(
            server_url=server_url,
            current_version=PRODUCT_VERSION,
            updates_dir=local_data_dir / "updates",
            logger=self.logger,
            parent=self._host_root,
        )
        self.feedback_client = feedback_controller or FeedbackController(
            server_url=server_url,
            app_version=PRODUCT_VERSION,
            log_path=local_data_dir / "logs" / LOG_FILENAME,
            logger=self.logger,
            parent=self._host_root,
        )
        self.hd_packs = hd_pack_controller or HdPackController(
            server_url=server_url,
            hd_root=hd_root,
            logger=self.logger,
            parent=self._host_root,
        )
        self.pet_store = pet_store_controller or PetStoreController(
            server_url=server_url,
            user_pets_root=user_pets_root,
            hd_root=hd_root,
            uhd_root=uhd_root,
            preview_cache_dir=local_data_dir / "cache" / "store-previews",
            logger=self.logger,
            parent=self._host_root,
        )
        self.pet_store.bind_hd_controller(self.hd_packs)
        self.addon_packs = addon_pack_controller or AddonPackController(
            server_url=server_url,
            addon_root=addon_root,
            logger=self.logger,
            parent=self._host_root,
        )
        self.music_packs = music_pack_controller or MusicPackController(
            server_url=server_url,
            music_packs_root=music_packs_root,
            logger=self.logger,
            parent=self._host_root,
        )
        self.storage_usage_cache = StorageUsageCache(self.active_storage_root(), self._host_root)
        self._storage_measured_at = monotonic()
        self.storage_usage_cache.changed.connect(self._storage_measurement_changed)
        self.wallpaper_catalog = WallpaperCatalog(self.active_storage_root(), server_url=server_url)
        self.wallpapers = WallpaperDownloadController(
            catalog=self.wallpaper_catalog,
            server_url=server_url,
            logger=self.logger,
            parent=self._host_root,
        )
        self.wallpapers.exportCompleted.connect(self._on_wallpaper_exported)
        self.wallpapers.assetCompleted.connect(self._invalidate_storage_usage)
        self.wallpapers.catalogChanged.connect(self._invalidate_storage_usage)
        self.wallpaper_sync = WallpaperSyncController(
            parent=self._host_root, backend=wallpaper_backend, state_root=wallpaper_sync_root,
            user_wallpaper=self._bound_wallpaper, request_official=self.wallpapers.request_official,
            context_is_current=self._wallpaper_context_is_current,
        )
        self.wallpapers.catalogChanged.connect(self.wallpaper_sync.refresh)
        self.storage_migration = StorageMigrationController(
            commit_callback=self._commit_storage_switch,
            prepare_callback=self._prepare_storage_switch,
            rollback_callback=self._rollback_storage_switch,
            file_access=self._voice_files,
            downloads_active=self._storage_downloads_active,
            logger=self.logger,
            parent=self._host_root,
        )
        self.storage_migration.migrationCompleted.connect(self._on_storage_migration_completed)
        self.storage_migration.stateChanged.connect(
            lambda: self.wallpaper_sync.set_storage_migrating(self.storage_migration.is_busy)
        )
        self.hd_packs.file_access = self._voice_files
        self.pet_store.file_access = self._voice_files
        self.addon_packs.file_access = self._voice_files
        self.music_packs.file_access = self._voice_files
        for controller in (self.hd_packs, self.pet_store, self.addon_packs, self.music_packs, self.wallpapers):
            controller.storage_switch_in_progress = lambda: self._shut_down or self.storage_migration.is_busy
        for controller in (self.hd_packs, self.pet_store, self.addon_packs, self.music_packs):
            controller.confirm_large_install = self._confirm_large_install
        self.hd_packs.install_verifier = partial(self._verify_pack_install, self.hd_packs)
        self.pet_store.install_verifier = partial(self._verify_pack_install, self.pet_store)
        self.addon_packs.install_verifier = self._verify_addon_install
        self._auto_check_updates = (
            QGuiApplication.platformName() != "offscreen"
            if auto_check_updates is None
            else bool(auto_check_updates)
        )
        self.updater.updateAvailable.connect(self._on_update_available)
        self.updater.deltaApplyStarted.connect(self.request_quit)
        self.hd_packs.packInstalled.connect(self._on_hd_pack_installed)
        self.pet_store.packInstalled.connect(self._on_store_pack_installed)
        self.addon_packs.packInstalled.connect(self._on_addon_pack_installed)
        self.addon_packs.packRemoved.connect(self._on_addon_pack_changed)
        self.music_packs.packInstalled.connect(self._on_music_pack_changed)
        self.music_packs.packRemoved.connect(self._on_music_pack_changed)
        for controller in (self.hd_packs, self.pet_store, self.addon_packs, self.music_packs):
            controller.packInstalled.connect(self._invalidate_storage_usage)
            controller.packRemoved.connect(self._invalidate_storage_usage)
        self.ui = CompanionUIManager(self)
        self.wallpaper_sync.stateChanged.connect(lambda: self.ui._status(self.wallpaper_sync.message))
        self.tuning.saveFailed.connect(self.ui._status)
        menu_controller = primary.menu_controller if primary is not None else None
        if tray_factory is TrayController:
            self.tray = tray_factory(None, menu_controller, menu=SlimTrayMenu(self.ui),
                                    parent=self._host_root, on_activate=self.activate)
        else:
            self.tray = tray_factory(primary.window if primary else None, menu_controller)
        if primary is not None:
            self.tray.set_companion_icon(primary._pet_icon, primary.catalog.display_name)
        self.hook = hook_factory(
            self._hook_hit_test,
            enabled=self._session_hover_digits_enabled,
        )
        self._preview_warmup = QTimer(self._host_root)
        self._preview_warmup.setInterval(250)
        self._preview_warmup.timeout.connect(self._warm_next_preview)
        self._preview_job: tuple[PetPreviewStore, _PendingPreview, Future[PreparedPreview]] | None = None
        self._update_check_timer = QTimer(self._host_root)
        self._update_check_timer.setSingleShot(True)
        self._update_check_timer.setInterval(4000)
        self._update_check_timer.timeout.connect(self._run_auto_update_check)

        if primary is not None:
            primary.connect_window()
        if hasattr(self.hook, "set_input_snapshot"):
            self.hook.digit_intent_pressed.connect(self._digit_intent_pressed)
        else:
            self.hook.digit_pressed.connect(self._digit_pressed)
        self.hook.hook_failed.connect(self._hook_failed)
        self._screen_connections = [
            self.qapp.screenAdded.connect(self._screen_added),
            self.qapp.screenRemoved.connect(self._screen_removed),
        ]
        for screen in self.qapp.screens():
            self._connect_screen(screen)

        if primary is not None:
            primary.contextCommitted.connect(self.wallpaper_sync.on_context_committed)
            primary._show_frame(prepared.idle_frame)
            primary._restore_position()
            primary._refresh_hover_snapshot()
        self.restore_instances()
        self._configure_wallpaper_sync()
        if migrate_primary:
            self._save_settings()
        self._publish_pets(self._pet_snapshot)

        # A large registry can leave the oldest generation due for a full
        # scan. Pay that pause once before showing any window, never from a
        # playback tick. Respect disabled or customized collection settings.
        young_limit, _, old_limit = gc.get_threshold()
        if (self.instances and gc.isenabled() and young_limit > 0 and old_limit > 0
                and gc.get_count()[2] >= old_limit):
            gc.collect(2)

    @property
    def primary_instance(self) -> PetInstance | None:
        return self.instance_router.instances.get(self.instance_router.primary_instance_id)

    @property
    def instances(self) -> dict[str, PetInstance]:
        return self.instance_router.instances

    @property
    def _deferred_pet_id(self) -> str | None:
        return self.primary_instance.deferred_pet_id if self.primary_instance else None

    @_deferred_pet_id.setter
    def _deferred_pet_id(self, value: str | None) -> None:
        if self.primary_instance:
            self.primary_instance.deferred_pet_id = value

    @property
    def _migrated_missing_pet_id(self) -> str | None:
        return self.primary_instance.migrated_missing_pet_id if self.primary_instance else None

    @_migrated_missing_pet_id.setter
    def _migrated_missing_pet_id(self, value: str | None) -> None:
        if self.primary_instance:
            self.primary_instance.migrated_missing_pet_id = value

    @property
    def _settings(self) -> AppSettings:
        return self._saved_settings

    @_settings.setter
    def _settings(self, settings: AppSettings) -> None:
        previous = getattr(self, "_saved_settings", None)
        self._saved_settings = settings
        if previous is not None and previous.animation_speed != settings.animation_speed:
            now = self._now_ms()
            for pet in self.instances.values():
                pet.playback.speed_changed(pet, previous.animation_speed, now)
                pet._sync_animation_timer_pacing(speed_changed=True)
        pet = self.primary_instance
        if pet is not None and pet.instance_id == settings.primary_instance_id:
            pet.scale_percent = settings.scale_percent
            pet.always_on_top = settings.always_on_top
            pet.screen_name = settings.screen_name
            pet.relative_x = settings.relative_x
            pet.relative_y = settings.relative_y

    def _instance_generation_is_current(self, instance_id: str, generation: int) -> bool:
        pet = self.instance_router.get(instance_id)
        return pet is not None and pet.generation == generation and not self._shut_down

    def ai_persona(self, pet_id: str) -> PetPersonaDefinition:
        definition = self._pet_snapshot.by_id(pet_id)
        if definition is None:
            raise ValueError("Unknown chat companion.")
        return resolve_persona(pet_id, definition.display_name, definition.persona, self._settings.ai_persona_overrides)

    def save_ai_persona(self, pet_id: str, persona: PetPersonaDefinition | None) -> None:
        definition = self._pet_snapshot.by_id(pet_id)
        if definition is None or definition.pet_id != pet_id:
            raise ValueError("Unknown chat companion.")
        overrides = dict(self._settings.ai_persona_overrides)
        if persona is None:
            overrides.pop(pet_id, None)
        else:
            chat_actions = {action for actions in definition.chat_actions_by_form().values() for action in actions}
            overrides[pet_id] = parse_persona(
                persona.to_dict(), chat_actions,
                reserved_action_ids={action.action_id for action in definition.actions},
            )
        updated = replace(self._settings, ai_persona_overrides=overrides)
        self._save_settings(updated)
        self._settings = updated

    def save_ai_settings(self, *, ai_enabled: bool, ai_provider_id: str, ai_base_url: str, ai_model: str) -> None:
        validate_ai_settings(ai_provider_id, ai_base_url, ai_model)
        updated = replace(self._settings, ai_enabled=bool(ai_enabled), ai_provider_id=ai_provider_id,
                          ai_base_url=ai_base_url, ai_model=ai_model)
        self._save_settings(updated)
        self._settings = updated
        self.ai_conversation.configuration_changed()

    def handle_body_click(self, hit: BodyHit) -> None:
        pet = self.instance_router.get(hit.instance_id)
        if pet is not None:
            pet.handle_body_click(hit)

    @staticmethod
    def _cursor_position():
        return QCursor.pos()

    @staticmethod
    def _cursor_angle(*args, **kwargs):
        return cursor_angle(*args, **kwargs)

    @staticmethod
    def _autoplay_factory(*args, **kwargs):
        return AutoplayBucketScheduler(*args, **kwargs)

    def add_instance_for_testing(self, instance_id: str, pet_id: str | None = None) -> PetInstance:
        return self._create_pet_instance(instance_id, pet_id or self._settings.pet_id)

    def _require_gui_thread(self) -> None:
        if QThread.currentThread() != self._host_root.thread():
            raise RuntimeError("Pet lifecycle and settings changes must run on the GUI thread")

    def update_instance_settings(self, instance_id: str, **changes) -> None:
        if not self._shut_down:
            self._merge_instance_settings(instance_id, **changes)

    def _merge_instance_settings(self, instance_id: str, **changes) -> None:
        self._require_gui_thread()
        record = self._settings.instances[instance_id]
        if "instance_id" in changes:
            raise ValueError("An instance ID cannot be changed")
        if type(changes.get("scale_percent")) is int:
            changes["scale_percent"] = clamp_scale_percent(changes["scale_percent"])
        updated = SettingsStore.normalize_instance(replace(record, **changes))
        if updated != record:
            self._settings = replace(self._settings, instances={**self._settings.instances, instance_id: updated})
            instance = self.instances.get(instance_id)
            if instance is not None:
                instance.apply_placement(updated)
            self._schedule_save_settings()

    def spawn_pet(
        self, pet_id: str, *, instance_id: str | None = None, placement: InstanceSettings | None = None,
        focus: bool = True,
    ) -> PetInstance:
        self._require_gui_thread()
        if instance_id is None:
            instance_id = placement.instance_id if placement is not None else f"p_{uuid4().hex}"
        if not is_valid_instance_id(instance_id) or not is_valid_pet_id(pet_id):
            raise ValueError("Invalid instance or pet ID")
        if placement is None:
            placement = InstanceSettings(instance_id, pet_id)
        elif placement.instance_id != instance_id or placement.pet_id != pet_id:
            raise ValueError("Placement must refer to the requested instance and pet")
        placement = SettingsStore.normalize_instance(placement)
        if instance_id in self._settings.instances:
            raise ValueError(f"Instance already configured: {instance_id}")
        instance = self._create_pet_instance(instance_id, pet_id, placement=placement, activate=focus)
        updated = replace(
            self._settings, instances={**self._settings.instances, instance_id: placement},
            active_instances=(*self._settings.active_instances, instance_id),
            primary_instance_id=self._settings.primary_instance_id or instance_id,
        )
        try:
            self._save_settings(updated)
        except Exception:
            self.close_instance(instance_id, persist=False)
            raise
        self._settings = updated
        if focus:
            self.instance_router.set_focused(instance_id)
        self.ui.refresh()
        return instance

    def _placement_dpr(self, placement: InstanceSettings | None) -> float:
        screen = next((s for s in self.qapp.screens() if placement and s.name() == placement.screen_name),
                      self.qapp.primaryScreen())
        return screen.devicePixelRatio() if screen else 1.0

    def _check_spawn_capacity(
        self, snapshot: PetRegistrySnapshot, definition: PetDefinition, placement: InstanceSettings | None,
    ) -> RenderCapacity:
        dpr = self._placement_dpr(placement)
        scale = placement.scale_percent if placement else self._settings.scale_percent
        form = placement.form_id if placement and placement.pet_id == definition.pet_id else ""
        frame_bytes, decode_bytes = snapshot.opening_memory_bytes(definition, form, scale, dpr)
        retained = sum(p.window.displayed_image_bytes() for p in self.instances.values())
        active = len(self.instances)
        uhd = definition.pack_tier == "uhd" or any(p.definition.pack_tier == "uhd" for p in self.instances.values())
        required = retained + frame_bytes + decode_bytes
        capacity = self.render_resources.evaluate_spawn_capacity(
            active, uhd=uhd, required_bytes=required, decode_bytes=decode_bytes, allow_above_soft=True,
        )
        if not capacity.accepted:
            raise _SpawnCapacityError(f"Cannot create another pet instance: {capacity.reason} "
                                      f"(hard cap {capacity.hard_limit}, required {required} bytes)")
        return capacity

    def _prepare_pack_media[T](
        self, directories: frozenset[Path], work: Callable[[], T], *,
        excluded_directories: frozenset[Path] = frozenset(),
        allowed_changes: frozenset[PackFileChange] = frozenset(),
    ) -> T:
        try:
            with self.render_resources.directory_read(
                directories, excluded_directories=excluded_directories, allowed_changes=allowed_changes,
            ) as run:
                return self._startup_media(lambda: run(work))
        except DirectoryReadUnavailable as error:
            raise ReloadUnavailable(str(error)) from error

    def _prepare_directory_media[T](
        self, definition: PetDefinition, work: Callable[[], T], *, snapshot: PetRegistrySnapshot | None = None,
        allowed_changes: frozenset[PackFileChange] = frozenset(),
    ) -> T:
        snapshot = self._pet_snapshot if snapshot is None else snapshot
        return self._prepare_pack_media(snapshot.preparation_directories(definition), work,
                                        allowed_changes=allowed_changes)

    def _pet_scan_roots(self) -> frozenset[Path]:
        registry = self.pet_registry
        if not isinstance(registry, PetRegistry):
            return frozenset()
        return frozenset(path.resolve() for path in (
            registry.bundled_root, registry.user_root, registry.hd_root, registry.uhd_root, registry.addon_root,
        ) if path is not None)

    def _create_pet_instance(
        self, instance_id: str, pet_id: str, *, placement: InstanceSettings | None = None, activate: bool = True,
    ) -> PetInstance:
        if self._shut_down or instance_id in self.instances or instance_id in self._starting_instances:
            raise ValueError(f"Cannot create instance {instance_id!r}")
        if self.storage_migration.is_busy:
            raise ValueError("Cannot spawn while switching storage")
        snapshot = self._pet_snapshot
        registry = self.pet_registry
        definition = snapshot.by_id(pet_id)
        if definition is None:
            raise ValueError(f"Unknown pet: {pet_id}")
        if self._definition_blocked(definition):
            raise ValueError("灵伴资源正在更新，请稍后重试。")
        self._check_spawn_capacity(snapshot, definition, placement)
        settings = self._settings
        record = settings.instances.get(instance_id)
        overrides = settings.overrides_for(definition.pet_id)
        opening_dpr = self._placement_dpr(placement)
        instance = PetInstance(self, instance_id, pet_id, Random(), placement=placement)
        self._starting_instances.add(instance_id)

        def prepare():
            catalog = registry.load_inspected_catalog(snapshot, definition) if isinstance(registry, PetRegistry) else None
            return instance._prepare_pet(
                definition, catalog=catalog, opening_dpr=opening_dpr, settings_snapshot=settings, overrides=overrides,
            )

        try:
            prepared = self._prepare_directory_media(definition, prepare)
            current = self._settings
            current_overrides = current.overrides_for(definition.pet_id)
            if (self._shut_down or self.storage_migration.is_busy or instance_id in self.instances
                    or record != current.instances.get(instance_id)):
                raise _SpawnPreparationInvalidated(f"Instance or storage changed while preparing {instance_id!r}")
            if (snapshot is not self._pet_snapshot or registry is not self.pet_registry
                    or snapshot.by_id(pet_id) is not definition or self._definition_blocked(definition)
                    or not self.render_resources.is_valid(prepared.revision)):
                raise _SpawnPreparationInvalidated(f"Pet resources changed while preparing {instance_id!r}")
            if (current.effects_quality != settings.effects_quality
                    or current.auto_form_switch_enabled != settings.auto_form_switch_enabled
                    or current.form_switch_mode != settings.form_switch_mode
                    or current_overrides.form_weights != overrides.form_weights
                    or current_overrides.action_weights != overrides.action_weights
                    or (placement is None and current.scale_percent != settings.scale_percent)):
                raise _SpawnPreparationInvalidated(f"Pet playback settings changed while preparing {instance_id!r}")
            capacity = self._check_spawn_capacity(snapshot, definition, placement)
            empty_desktop = self.primary_instance is None
            instance.bind(definition, prepared, self._window_factory, qa_window=self._qa_window)
            self.instance_router.register(instance)
            instance.contextCommitted.connect(self.wallpaper_sync.on_context_committed)
            instance.connect_window()
            instance._show_frame(prepared.idle_frame)
            instance._restore_position()
            if self._host_started:
                instance.start(startup=not activate)
        except BaseException:
            if self.instance_router.get(instance_id) is instance:
                self.instance_router.unregister(instance_id)
                self.music.release_instance(instance_id, instance.generation)
            if hasattr(instance, "voice"):
                instance.voice.close()
                instance._stop_action_audio()
            if hasattr(instance, "_preloader"):
                instance._preloader.shutdown()
            if hasattr(instance, "_render_session"):
                instance._render_session.detach()
            if hasattr(instance, "window"):
                instance.window.deleteLater()
            instance.deleteLater()
            raise
        finally:
            self._starting_instances.discard(instance_id)
        if empty_desktop:
            self.tray.set_companion_icon(instance._pet_icon, instance.catalog.display_name)
        if self._host_started:
            self._configure_wallpaper_sync()
        if len(self.instances) > capacity.soft_limit:
            self.tray.show_message(PRODUCT_NAME, f"已超过建议的 {capacity.soft_limit} 只同屏灵伴，可能影响播放流畅度。")
        return instance

    def restore_instances(self) -> list[PetInstance]:
        self._require_gui_thread()
        if self._shut_down or self.storage_migration.is_busy:
            return []
        restored = []
        for instance_id in self._settings.active_instances:
            if self._shut_down or self.storage_migration.is_busy:
                break
            instance = self.instances.get(instance_id)
            if instance is None:
                record = self._settings.instances.get(instance_id)
                if record is None or instance_id in self._starting_instances:
                    continue
                requested = record.pet_id
                definition = self._pet_snapshot.by_id(requested)
                if definition is not None and self._definition_blocked(definition):
                    continue
                candidates = dict.fromkeys((requested, DEFAULT_PET_ID, *(p.pet_id for p in self._pet_snapshot.pets)))
                deferred = self._scan_missed_pet(self._pet_snapshot, requested)
                for candidate in candidates:
                    if self._pet_snapshot.by_id(candidate) is None:
                        continue
                    try:
                        instance = self._create_pet_instance(instance_id, candidate, placement=record, activate=False)
                    except (_SpawnCapacityError, _SpawnPreparationInvalidated) as error:
                        self.logger.warning("Deferred %s: %s", instance_id, error)
                        break
                    except (ValueError, OSError, DecodeBudgetBusy) as error:
                        if is_render_budget_error(error):
                            self.logger.warning("Deferred %s: %s", instance_id, error)
                            break
                        self.logger.warning("Cannot restore %s with %s: %s", instance_id, candidate, error)
                        if candidate == requested and (isinstance(error, OSError) or isinstance(error.__cause__, OSError)):
                            deferred = True
                        continue
                    if candidate != requested:
                        if deferred:
                            instance.requested_pet_id = instance.deferred_pet_id = requested
                        else:
                            instance.migrated_missing_pet_id = requested
                            self.update_instance_settings(instance_id, pet_id=candidate, form_id="")
                    break
            if instance is not None:
                restored.append(instance)
        restored = [pet for pet in restored if self.instances.get(pet.instance_id) is pet]
        primary_id = self._settings.primary_instance_id
        if primary_id in self.instances and self.instance_router.primary_instance_id != primary_id:
            self.set_primary(primary_id)
        # The primary can have been bound first for the legacy startup seams.
        # Promotion after a close follows the persisted desktop order.
        for instance in restored:
            self.instances[instance.instance_id] = self.instances.pop(instance.instance_id)
        return restored

    def _sync_primary_pin(self) -> None:
        # The router may promote a different window after settings were saved.
        pet = self.primary_instance
        if pet is not None:
            pet.always_on_top = self._settings.always_on_top
            pet._apply_pin()  # checks the actual Qt flag before changing it

    def set_primary(self, instance_id: str) -> bool:
        self._require_gui_thread()
        pet = self.instance_router.get(instance_id)
        if self._shut_down or pet is None:
            return False
        updated = self._settings
        if instance_id in updated.instances and updated.primary_instance_id != instance_id:
            updated = replace(updated, primary_instance_id=instance_id)
            self._save_settings(updated, preserve_deferred=False)
        elif self.instance_router.primary_instance_id == instance_id:
            self._sync_primary_pin()
            self.ui.refresh()
            return True
        self.instance_router.primary_instance_id = instance_id
        self._settings = updated
        self._sync_primary_pin()
        self._configure_wallpaper_sync()
        self.tray.set_companion_icon(pet._pet_icon, pet.catalog.display_name)
        self.ui.refresh()
        return True

    def show_all_instances(self) -> None:
        self._require_gui_thread()
        if not self._shut_down:
            for pet in self.instances.values():
                pet.window.show()
            self._publish_input_snapshot()

    def hide_all_instances(self) -> None:
        self._require_gui_thread()
        for pet in self.instances.values():
            pet.window.hide()
        self._publish_input_snapshot()

    def _close_pet_instance(self, instance_id: str) -> None:
        self.close_instance(instance_id)

    def close_instance(self, instance_id: str, *, persist: bool = True) -> bool:
        self._require_gui_thread()
        instance = self.instance_router.get(instance_id)
        if self._shut_down or instance is None:
            return False
        if persist and instance_id in self._settings.instances:
            records = self._settings.instances.copy()
            del records[instance_id]
            active = tuple(i for i in self._settings.active_instances if i != instance_id)
            primary = self._settings.primary_instance_id
            if primary == instance_id:
                primary = next((i for i in active if i in self.instances), next(iter(active), ""))
            updated = replace(self._settings, instances=records, active_instances=active, primary_instance_id=primary)
            self._save_settings(updated, preserve_deferred=False)
            self._settings = updated
        was_primary = self.primary_instance is instance
        self.wallpaper_sync.on_instance_closed(instance_id)
        self.ui.instance_removed(instance_id)
        instance.begin_close()
        self.instance_router.unregister(instance_id)
        if was_primary:
            self._sync_primary_pin()
        self._configure_wallpaper_sync()
        self._publish_input_snapshot()
        self._retiring_instances.add(instance)
        self._retirement_timer.start()
        self._finish_retirement(instance, monotonic() + 0.35)
        if was_primary and self.primary_instance is not None:
            primary = self.primary_instance
            primary._sync_form_music()
            self.tray.set_companion_icon(primary._pet_icon, primary.catalog.display_name)
        elif not self.instances:
            self.tray.set_companion_icon(QImage(), "")
        self.ui.refresh()
        return True

    def _finish_retirement(self, instance: PetInstance, deadline: float) -> bool:
        if instance.finish_close(deadline=deadline) is False:
            return False
        self._retiring_instances.remove(instance)
        instance.window.deleteLater()
        instance.deleteLater()
        if not self._retiring_instances:
            self._retirement_timer.stop()
        return True

    def _poll_retirements(self) -> None:
        for instance in tuple(self._retiring_instances):
            self._finish_retirement(instance, monotonic())

    def dispatch_menu(self, command: MenuCommand) -> None:
        if self._shut_down:
            return
        if command.kind == "quit":
            self.request_quit()
            return
        if command.kind in {"download_wallpaper", "download_wallpaper_asset", "set_wallpaper_asset"}:
            self._download_wallpaper_command(command)
            return
        if command.kind == "restore_wallpaper":
            self.wallpaper_sync.restore()
            self.wallpapers.cancel_official()
            return
        target = self.instance_router.resolve_target(command.instance_id)
        if command.instance_id is not None and target is None:
            return
        if command.kind == "video_decode_mode":
            if command.value not in VALID_VIDEO_DECODE_MODES:
                raise ValueError(f"unsupported video decode mode: {command.value}")
            updated = replace(self._settings, video_decode_mode=command.value)
            self._apply_preference(updated)
            for pet in self.instances.values():
                pet.window.set_video_decode_mode(updated.video_decode_mode)
            self.ui.refresh(force=True)
            return
        if command.kind == "ui_theme":
            if command.value not in VALID_UI_THEMES:
                raise ValueError(f"unsupported UI theme: {command.value}")
            updated = replace(self._settings, ui_theme=command.value)
            self._apply_preference(updated)
            for pet in self.instances.values():
                pet.voice.configure(updated)
            self.tuning.settingsChanged.emit()
            self.ui.refresh(force=True)
            return
        if command.kind == "toggle" and command.target == "startup_enabled":
            self.startup_manager.set_enabled(bool(command.value))
            self.ui.refresh(force=True)
            return
        if self._dispatch_resource_command(command):
            self.ui.refresh(force=command.kind.startswith("store_"))
            return
        if command.kind == "summon_pet":
            self.spawn_pet(str(command.value))
            return
        if command.kind == "focus_instance" and target is not None:
            self.activate(target.instance_id)
            return
        if command.kind == "close_instance" and target is not None:
            self.close_instance(target.instance_id)
            return
        if command.kind == "instance_visible" and target is not None:
            target.window.setVisible(bool(command.value))
            self._publish_input_snapshot()
            return
        if command.kind in {"wallpaper_sync_enabled", "wallpaper_restore_on_exit", "wallpaper_owner_instance_id"}:
            if command.kind == "wallpaper_owner_instance_id":
                if command.value != "" and not is_valid_instance_id(command.value):
                    raise ValueError("无效的壁纸联动实例。")
            elif type(command.value) is not bool:
                raise ValueError("壁纸联动选项需要布尔值。")
            self._update_wallpaper_settings(**{command.kind: command.value})
            return
        if command.kind == "wallpaper_binding" and target is not None:
            self._choose_wallpaper_binding(target, command)
            return
        if target is not None:
            target.handle_menu(command)
        elif command.instance_id is None and not self.instances:
            if command.kind == "pet":
                self.spawn_pet(str(command.value))
            elif command.kind == "toggle" and command.target in {
                "menu_details_enabled", "auto_update_check_enabled", "sound_enabled", "voice_enabled", "voice_on_click_enabled",
                "voice_subtitles_enabled",
            }:
                updated = replace(self._settings, **{command.target: bool(command.value)})
                self._apply_preference(updated)
                if command.target == "sound_enabled":
                    self.music.configure(sound_enabled=updated.sound_enabled)
                self.ui.refresh(force=True)

    def _dispatch_resource_command(self, command: MenuCommand) -> bool:
        kind = command.kind
        if kind == "refresh_pets":
            self._refresh_pets(notify=True)
            return True
        if kind == "open_pets_directory":
            self._open_user_pet_directory()
            return True
        if kind == "open_storage_directory":
            self._open_storage_directory()
            return True
        if kind == "change_storage_directory":
            self._prompt_change_storage_directory(command.value)
            return True
        if kind == "reset_storage_directory":
            self._prompt_reset_storage_directory()
            return True
        if kind in {"hd_pack_mode", "pack_tier_mode"}:
            self._set_hd_pack_mode(str(command.target or ""), command.value)
            return True
        if kind == "hd_pack_remove":
            self._remove_hd_pack(str(command.target or ""))
            return True
        if kind == "store_remove_variant":
            self._remove_store_variant(str(command.target or ""), str(command.value))
            return True
        if kind == "store_remove_pet":
            self._remove_store_pet(str(command.target or ""))
            return True
        if kind == "store_dismiss_migration":
            self._migrated_missing_pet_id = None
            return True
        if kind == "addon_pack_remove":
            self._remove_addon_pack(str(command.target or ""), str(command.value or ""))
            return True
        if kind == "music_pack_remove":
            self.music_packs.remove_pack(str(command.target or command.value or ""))
            return True
        return False

    def _music_import_current(self, instance_id: str, generation: int, form_id: str) -> bool:
        pet = self.instance_router.get(instance_id)
        return (not self._shut_down and pet is not None and not pet.is_stale(generation)
                and pet.stable_form_id == form_id)

    def _music_import_finished(self, tracks, error: Exception | None) -> None:
        if error is not None and not self._shut_down:
            self.logger.warning("Could not import music: %s", error)
            self.ui._status(f"导入音乐失败：{error}", tone="error")

    def _form_track_finished(self, owner: MusicOwner, token: int) -> None:
        pet = self.instance_router.get(owner.instance_id)
        if (pet is not None and pet.generation == owner.generation and pet.stable_form_id == owner.form_id
                and self.music.is_finished_track(owner, token)):
            if delay := pet.window.click_retry_delay_ms:
                QTimer.singleShot(delay, pet, partial(self._form_track_finished, owner, token))
            else:
                pet._retry_form_track_restore(owner)

    def _music_state_changed(self) -> None:
        owner = self.music.owner
        for instance in self.instance_router.instances.values():
            action = instance._music_replaced_action
            if instance.is_closing or action is None:
                continue
            if (self.music.paused or self.music.form_music_mode == "action_audio" or
                    (owner is not None and (owner.kind != "form" or owner.instance_id != instance.instance_id))):
                instance._reconcile_action_audio(action)
        if owner is None or owner.kind != "form":
            return
        pet = self.instance_router.get(owner.instance_id)
        if pet is not None and pet.generation == owner.generation and pet._sounding_action is not None:
            if self.music.replaces_action_audio(
                pet._sounding_action, instance_id=pet.instance_id, generation=pet.generation,
            ):
                sounding_action = pet._sounding_action
                pet._stop_action_audio()
                pet._music_replaced_action = sounding_action

    def _form_track_failed(self, owner: MusicOwner, token: int) -> None:
        pet = self.instance_router.get(owner.instance_id)
        if (pet is not None and self.music.is_failed_track(owner, token) and pet.generation == owner.generation
                and pet.stable_form_id == owner.form_id and pet._music_replaced_action is not None):
            pet._reconcile_action_audio(pet._music_replaced_action)

    def _sync_music_ducking(self) -> None:
        self.music.set_ducked(self.voice_arbitrator.active_audio or self.sfx_arbitrator.has_active_sfx())

    def _digit_intent_pressed(self, intent: DigitIntent) -> None:
        if not self._shut_down:
            pet = self.instance_router.resolve_digit_intent(intent)
            if pet is not None:
                pet._digit_pressed(intent.digit)

    def _digit_pressed(self, digit: int) -> None:
        pet = self.primary_instance
        if not self._shut_down and pet is not None and not self.ui.focus_blocks_digits:
            pet._digit_pressed(digit)

    def _animation_tick(self, *, surface_arrived: bool = False) -> None:
        """Tick through the original facade when a legacy caller drives the clock."""
        pet = self.primary_instance
        if pet is not None:
            pet._tick_playback(self, surface_arrived)

    def _window_raised(self, instance_id: str) -> None:
        self.instance_router.note_raised(instance_id)
        self._publish_input_snapshot()

    def _window_input_changed(self, instance_id: str) -> None:
        self._schedule_input_snapshot()

    def _schedule_input_snapshot(self, cursor: QPoint | None = None) -> None:
        if self._shut_down or "hook" not in vars(self):
            return
        # Never leave a positive sample installed across a queued geometry
        # update. The hook still owns the releases of already consumed keys.
        previous = self._last_input_snapshot
        if previous is not None and previous.hovered:
            self._last_input_snapshot = InputSnapshot()
            self.hook.set_input_snapshot(self._last_input_snapshot)
        self._snapshot_cursor = cursor
        if not self._snapshot_timer.isActive():
            self._snapshot_timer.start(0)

    def _flush_input_snapshot(self) -> None:
        self._publish_input_snapshot(self._snapshot_cursor)

    def _poll_input_cursor(self) -> QPoint:
        """Share a single cursor sample and routing pass across the gaze timers."""
        now = self._now_ms()
        if self._poll_cursor is None or not 0 <= now - self._poll_time_ms < 50:
            self._poll_cursor = self._cursor_position()
            self._poll_time_ms = now
            self._publish_input_snapshot(self._poll_cursor)
        return self._poll_cursor

    def _publish_input_snapshot(self, cursor: QPoint | None = None) -> None:
        self._snapshot_timer.stop()
        self._snapshot_cursor = None
        hook = vars(self).get("hook")
        if hook is not None and hasattr(hook, "set_input_snapshot"):
            if self._shut_down:
                snapshot = InputSnapshot()
            else:
                point = cursor if cursor is not None else self._cursor_position()
                snapshot = self.instance_router.publish_snapshot(
                    QPointF(point), panel_blocks_digits=self.ui.focus_blocks_digits
                )
            if snapshot != self._last_input_snapshot:
                hook.set_input_snapshot(snapshot)
                self._last_input_snapshot = snapshot

    @property
    def settings(self) -> AppSettings:
        projected = self._settings
        primary = self.primary_instance
        if (primary is not None and primary.instance_id in projected.active_instances
                and projected.primary_instance_id != primary.instance_id):
            projected = replace(projected, primary_instance_id=primary.instance_id)
        effective_hover = (
            self._settings.hover_digits_enabled
            and self._session_hover_digits_enabled
            and self._hook_available
        )
        if effective_hover == self._settings.hover_digits_enabled:
            return projected
        return replace(projected, hover_digits_enabled=effective_hover)

    @property
    def pet_choices(self) -> tuple[tuple[str, str], ...]:
        return self._pet_snapshot.choices

    def _scan_pets(
        self,
        pet_id: str,
        *,
        validate_all: bool = False,
        hd_enabled: frozenset[str] | None = None,
        uhd_enabled: frozenset[str] | None = None,
        excluded_directories: frozenset[Path] = frozenset(),
    ) -> tuple[PetRegistrySnapshot, PetDefinition | None, AnimationCatalog | None]:
        scan = getattr(self.pet_registry, "refresh_with_selected", None)
        if scan is None:
            snapshot, validated = self.pet_registry.refresh(), None
        elif isinstance(self.pet_registry, PetRegistry):
            snapshot, validated = scan(
                (pet_id, DEFAULT_PET_ID),
                publish=False,
                validate_all=validate_all,
                hd_enabled=hd_enabled,
                uhd_enabled=uhd_enabled,
                excluded_directories=excluded_directories | self._pack_recovery_pending,
            )
        elif hasattr(self.pet_registry, "publish_snapshot"):
            snapshot, validated = scan((pet_id, DEFAULT_PET_ID), publish=False)
        else:
            snapshot, validated = scan((pet_id, DEFAULT_PET_ID))
        if self._pack_recovery_pending and isinstance(self.pet_registry, PetRegistry):
            tier_roots = {root.absolute() for root in (
                self.pet_registry.user_root, self.pet_registry.hd_root, self.pet_registry.uhd_root,
            ) if root is not None}
            unavailable = {path.name for path in self._pack_recovery_pending if path.parent in tier_roots}
            unresolved = tuple(path for path in self._pack_recovery_pending
                               if path in tier_roots or path.parent in tier_roots)
            addon_root = self.pet_registry.addon_root
            incomplete_addons = set(snapshot.incomplete_addon_pet_ids)
            if addon_root is not None:
                for pet in snapshot.pets:
                    namespace = addon_root.absolute() / pet.pet_id
                    if any(path.is_relative_to(namespace) or namespace.is_relative_to(path)
                           for path in self._pack_recovery_pending):
                        incomplete_addons.add(pet.pet_id)
            snapshot = replace(
                snapshot,
                incomplete_addon_pet_ids=frozenset(incomplete_addons),
                scan_complete=snapshot.scan_complete and tier_roots.isdisjoint(self._pack_recovery_pending),
                unavailable_pet_ids=snapshot.unavailable_pet_ids | unavailable,
                issues=(*snapshot.issues, *(PetLoadIssue(path, "资源包安装需要恢复。") for path in unresolved)),
            )
        if self._storage_resolution.fallback_reason:
            snapshot = replace(snapshot, scan_complete=False)
        selected = snapshot.by_id(pet_id) or snapshot.by_id(DEFAULT_PET_ID)
        if selected is None and snapshot.pets:
            selected = snapshot.pets[0]
        catalog = (
            validated
            if isinstance(validated, AnimationCatalog)
            and selected is not None
            and validated.manifest_path == selected.manifest_path
            else None
        )
        return snapshot, selected, catalog

    def _startup_media[T](
        self, work: Callable[[], T], *, prime_gui: Callable[[], None] | None = None,
    ) -> T:
        """Deliver the exact startup result while Qt continues dispatching GUI events."""
        if self._shut_down:
            raise _SpawnPreparationInvalidated("Application closed during startup")
        loop = QEventLoop(self._host_root)
        result: list[T] = []
        errors: list[BaseException] = []
        preparation_context = copy_context()

        def load() -> None:
            try:
                result.append(preparation_context.run(work))
            except BaseException as error:
                errors.append(error)
            finally:
                try:
                    QMetaObject.invokeMethod(loop, "quit", Qt.ConnectionType.QueuedConnection)
                except RuntimeError:
                    pass  # Shutdown can retire the event loop before active work ends.

        self._startup_loops.add(loop)
        try:
            self.render_resources.schedule(loop, load, strip=False, priority=0)
            if prime_gui is not None:
                # Qt caches glyphs per thread. Overlap this work with the
                # catalog scan or first pose preparation before showing the pet.
                prime_gui()
            # GUI events dispatched while we wait must not enter a provisional reload batch.
            Context().run(loop.exec)
        finally:
            self._startup_loops.discard(loop)
            loop.deleteLater()
        if self._shut_down or not (result or errors):
            raise _SpawnPreparationInvalidated("Application closed during startup")
        if errors:
            raise errors[0]
        return result[0]

    def _prepare_startup_pet(
        self,
        primary: PetInstance,
        placement: InstanceSettings,
        catalog_factory: Callable[[], AnimationCatalog] | None,
    ) -> tuple[PetRegistrySnapshot, PetDefinition | None, _PreparedPet | None]:
        snapshot, selected, scanned_catalog = self._startup_media(
            lambda: self._scan_pets(primary.requested_pet_id), prime_gui=prewarm_subtitle_font,
        )
        opening_dpr = self._placement_dpr(placement)
        candidates = (selected, snapshot.by_id(DEFAULT_PET_ID), *snapshot.pets)
        tried: set[str] = set()
        for candidate in candidates:
            if candidate is None or candidate.pet_id in tried:
                continue
            tried.add(candidate.pet_id)
            try:
                self._check_spawn_capacity(snapshot, candidate, placement)
            except _SpawnCapacityError as error:
                self.logger.warning("Deferred %s: %s", primary.instance_id, error)
                return snapshot, None, None
            catalog = scanned_catalog if candidate is selected else None
            if candidate is selected and catalog_factory is not None:
                catalog = self._startup_media(catalog_factory)
            settings = self._settings
            overrides = settings.validated_overrides(snapshot)

            def prepare():
                opening_catalog = catalog
                if opening_catalog is None and isinstance(self.pet_registry, PetRegistry):
                    opening_catalog = self.pet_registry.load_inspected_catalog(snapshot, candidate)
                return primary._prepare_pet(
                    candidate, catalog=opening_catalog, overrides=overrides.get(candidate.pet_id, PetOverrides()),
                    opening_dpr=opening_dpr, settings_snapshot=settings,
                )

            try:
                voice = candidate.voice_pack
                warm = (partial(prewarm_voice_subtitles, voice, opening_dpr)
                        if voice is not None and settings.voice_subtitles_enabled else None)
                prepared = self._startup_media(prepare, prime_gui=warm)
            except (OSError, ValueError, DecodeBudgetBusy) as error:
                if is_render_budget_error(error):
                    self.logger.warning("Deferred %s: %s", primary.instance_id, error)
                    return snapshot, None, None
                self.logger.warning("Could not start pet %s: %s", candidate.pet_id, error)
                unavailable = snapshot.unavailable_pet_ids
                if isinstance(error, OSError) or isinstance(error.__cause__, OSError):
                    unavailable = unavailable | {candidate.pet_id}
                snapshot.previews.discard(candidate.pet_id)
                snapshot = replace(
                    snapshot,
                    pets=tuple(pet for pet in snapshot.pets if pet.pet_id != candidate.pet_id),
                    issues=(*snapshot.issues, PetLoadIssue(candidate.manifest_path.parent, str(error))),
                    unavailable_pet_ids=unavailable,
                )
            else:
                self._settings = replace(self._settings, pet_overrides=overrides)
                return snapshot, candidate, prepared
        raise ValueError("no valid desktop-pet packs are available")

    def _publish_pets(self, snapshot: PetRegistrySnapshot) -> None:
        if self._settings_writer is not None:
            self._settings_writer.drain()
        publish = getattr(self.pet_registry, "publish_snapshot", None)
        if publish is not None:
            publish(snapshot)

    @staticmethod
    def _scan_missed_pet(snapshot: PetRegistrySnapshot, pet_id: str) -> bool:
        if not snapshot.scan_complete:
            return True
        available = snapshot.by_id(pet_id)
        if available is not None and available.pet_id == pet_id:
            return False
        if pet_id in snapshot.unavailable_pet_ids:
            return True
        # An unreadable manifest may have a case-insensitive directory match.
        # Defer saving a fallback until a complete scan can resolve the ID.
        return available is None and pet_id.lower() in snapshot.unavailable_pet_ids

    def _settings_for_save(self, settings: AppSettings | None, preserve_deferred: bool) -> AppSettings:
        self._require_gui_thread()
        if settings is None:
            settings = self._settings
        if preserve_deferred:
            deferred = {}
            for instance in self.instances.values():
                record = settings.instances.get(instance.instance_id)
                if record and instance.deferred_pet_id and instance.deferred_pet_id != record.pet_id:
                    deferred[instance.instance_id] = replace(record, pet_id=instance.deferred_pet_id)
            if deferred:
                settings = replace(settings, instances=settings.instances | deferred)
        return settings

    def _save_settings(
        self, settings: AppSettings | None = None, *, snapshot: PetRegistrySnapshot | None = None,
        preserve_deferred: bool = True,
    ) -> None:
        settings = self._settings_for_save(settings, preserve_deferred)
        store = self.settings_store
        if self._settings_writer is not None:
            self._settings_writer.drain()
        if self._settings_conflict:
            raise SettingsConflictError("设置文件已变化，请重新载入设置后再保存。")
        scope = (store.using_pet_snapshot(snapshot)
                 if snapshot is not None and isinstance(store, SettingsStore) else nullcontext())
        previous_save = store.save_generation if isinstance(store, SettingsStore) else None
        with scope:
            try:
                store.save(settings)
            except SettingsConflictError as error:
                self._settings_written(error)
                raise
            except Exception:
                if previous_save is None or store.save_generation == previous_save:
                    raise
                self.logger.exception("Settings were saved before a post-commit operation failed")
        self._settings_conflict = False
        self._saved_generation = self._settings_generation
        try:
            self._settings_save_timer.stop()
            self.tuning.settings_saved()
        except Exception:
            self.logger.exception("Could not refresh the saved settings status")

    def _apply_preference(self, settings: AppSettings) -> None:
        # Injected stores without a writer have a synchronous save contract.
        if self._settings_writer is None:
            self._save_settings(settings)
        self._settings = settings
        if self._settings_writer is not None:
            self._schedule_save_settings(submit=True)

    def _schedule_save_settings(self, *, submit: bool = False) -> None:
        # Final placement capture can dirty the snapshot after timers stop.
        self._settings_generation += 1
        if self._shut_down or self._settings_conflict:
            return
        if submit:
            # Discrete commands can be read back immediately via store.drain().
            # High frequency sliders and geometry still debounce on the GUI.
            self._settings_save_timer.stop()
            self._queue_settings()
        else:
            self._settings_save_timer.start()

    def _queue_settings(self) -> None:
        if self._settings_conflict:
            return
        if self._settings_writer is None or self._shut_down:
            self._flush_settings()
            return
        try:
            self._queued_generation = self._settings_generation
            self.settings_store.save(self._settings_for_save(None, True), deferred=True)
        except Exception as error:
            self._settings_written(error)

    def _settings_written(self, error: Exception | None) -> None:
        if error is not None:
            if isinstance(error, SettingsConflictError):
                self._settings_conflict = True
                self._settings_save_timer.stop()
            self.logger.warning("Could not save application settings: %s", error)
            if not self._shut_down and not self._settings_save_timer.isActive():
                self.ui._status(f"设置尚未保存 · {error}")
        else:
            self._saved_generation = self._queued_generation
            if not self._shut_down and not self._settings_save_timer.isActive():
                self.tuning.settings_saved()

    def _flush_settings(self) -> None:
        self._settings_save_timer.stop()
        try:
            if self._settings_writer is not None:
                self._settings_writer.drain()
            if self._settings_conflict or (
                self._settings_writer is not None and self._saved_generation == self._settings_generation
            ):
                return
            self._save_settings()
        except Exception as error:
            self.logger.warning("Could not save application settings: %s", error)
            if not self._shut_down:
                self.ui._status(f"设置尚未保存 · {error}")

    def _pets_using_pack(self, directory: Path) -> tuple[PetInstance, ...]:
        directory = directory.resolve()
        return tuple(
            pet for pet in self.instance_router.instances.values()
            if not pet.is_closing and (
                pet.catalog.manifest_path.resolve().is_relative_to(directory)
                or directory.is_relative_to((self.addon_packs.addon_root / pet.pet_id).resolve())
                or (pet.pack_revision is not None and any(
                    path.is_relative_to(directory) for path in pet.pack_revision.asset_directories
                ))
            )
        )

    def _release_pack_media(self, change: PackFileChange) -> None:
        self._pack_changes.add(change)
        change.release_barriers += self.render_resources.close_directory(change, change.directory)
        change.release_barriers += release_speech_envelopes(change.directory)
        affected = self._pets_using_pack(change.directory)
        scan = self._music_scan
        if scan is not None and not scan.done():
            root = self.music_packs.music_packs_root.absolute()
            if change.directory.is_relative_to(root) or root.is_relative_to(change.directory):
                # Windows cannot rename an open catalog. Signal directly from
                # the worker, even if a newer scan supersedes its GUI callback.
                catalog_drained = Event()
                scan.add_done_callback(lambda _: catalog_drained.set())
                change.release_barriers += (catalog_drained,)
        if self._preview_job is not None:
            _, pending, future = self._preview_job
            if self._preview_in_directory(pending, change.directory) and not future.cancel() and not future.done():
                preview_drained = Event()
                future.add_done_callback(lambda _: preview_drained.set())
                change.release_barriers += (preview_drained,)
        failure = None
        try:
            self.music.suspend_pack_media(change.directory, self._pack_audio_blocked)
        except Exception as error:
            failure = error
        for pet in tuple(self.instance_router.instances.values()):
            try:
                pet.release_pack_media(change, suspend_rendering=pet in affected)
            except Exception as error:
                failure = failure or error
        # Invalidate detached sessions even on failure so rollback can rebind them.
        change.release_barriers += self.render_resources.invalidate_directory(change.directory)
        if affected:
            self._publish_input_snapshot()
        if failure is not None:
            raise failure

    def _pack_change_finished(self, change: PackFileChange) -> None:
        if change not in self._pack_changes:
            return
        if change.outcome == "recovery_required":
            self._block_unresolved_install(change.directory)
        elif change.rolled_back and change.outcome in {"restored", "aborted_before_mutation"}:
            self._restore_pack_changes({change})
        elif change.committed or change.outcome == "committed":
            # A standalone install already committed its new files. Old
            # grants cannot reopen those paths while the refresh is pending.
            self.sfx_arbitrator.retire_pack_media(change.directory)
            for pet in self.instance_router.instances.values():
                pet.voice.retire_pack_media(change.directory)

    def _block_unresolved_install(self, directory: Path) -> None:
        if self._shut_down:
            return
        directory = directory.absolute()
        guards = {change for change in self._pack_changes if change.directory == directory}
        already_blocked = any(change.directory == directory for change in self._quarantined_changes)
        self._pack_recovery_pending |= {directory}
        if not guards and not already_blocked:
            guard = PackFileChange(directory)
            guards.add(guard)
            try:
                self._release_pack_media(guard)
            except Exception:
                self.logger.exception("Could not suspend unresolved pack %s", directory)
        # Keep admission closed for these paths without pretending an installer
        # is still running. Recovery and changeFinished may report the same swap.
        self._quarantined_changes.update(guards)
        self._pack_changes.difference_update(guards)
        if already_blocked:
            return
        message = "已保留资源包备份。当前资源包无法验证，已暂停使用。"
        self.tray.show_message(PRODUCT_NAME, message)
        self.ui._status(message)

    def _unblock_pack_changes(self, changes: set[PackFileChange]) -> None:
        self.render_resources.reopen_directories(changes)
        self._pack_changes.difference_update(changes)

    def _restore_pack_changes(self, changes: set[PackFileChange]) -> None:
        for change in changes:
            if change.outcome == "recovery_required":
                self._block_unresolved_install(change.directory)
        changes = changes - self._quarantined_changes
        if not changes:
            return
        self._unblock_pack_changes(changes)
        affected = {pet for change in changes for pet in self._pets_using_pack(change.directory)}
        try:
            self.music.resume_pack_media()
        except Exception:
            self.logger.exception("Could not resume pack music")
        for pet in tuple(self.instance_router.instances.values()):
            try:
                pet.resume_pack_media(
                    resume_rendering=pet in affected and not self._pack_media_blocked(pet.catalog.manifest_path),
                )
            except Exception:
                self.logger.exception("Could not resume pack media for %s", pet.instance_id)
        if affected:
            self._publish_input_snapshot()

    def _pack_audio_blocked(self, path: Path) -> bool:
        return (any(path_in_pack(path, change.directory) for change in self._pack_changes)
                or any(path_in_pack(path, directory) for directory in self._pack_recovery_pending))

    def _pack_change_affects_pet(self, directory: Path, pet_id: str) -> bool:
        registry = self.pet_registry
        # A tier and its add-ons share a catalog. The add-on leaf is an add-on
        # ID, and standalone music packs do not have a pet owner.
        addon_owners = {
            root.resolve() / pet_id
            for root in (self.addon_packs.addon_root, getattr(registry, "addon_root", None))
            if root is not None
        }
        if directory in addon_owners or directory.parent in addon_owners:
            return True
        return any(
            directory == root.resolve() / pet_id
            for root in (
                self.pet_store.user_pets_root, self.pet_store.hd_root, self.pet_store.uhd_root, self.hd_packs.hd_root,
                getattr(registry, "bundled_root", None), getattr(registry, "user_root", None),
                getattr(registry, "hd_root", None), getattr(registry, "uhd_root", None),
            )
            if root is not None
        )

    def _pack_media_blocked(self, path: Path) -> bool:
        if not self._pack_changes and not self._quarantined_changes:
            return False
        directory = path.parent.resolve()
        for change in self._pack_changes | self._quarantined_changes:
            if directory.is_relative_to(change.directory):
                return True
            if any(directory.is_relative_to(pet.catalog.manifest_path.parent.resolve())
                   for pet in self._pets_using_pack(change.directory)):
                return True
        return False

    def _definition_blocked(self, definition: PetDefinition) -> bool:
        if not self._pack_changes and not self._quarantined_changes:
            return False
        addon_root = (self.addon_packs.addon_root / definition.pet_id).resolve()
        return self._pack_media_blocked(definition.manifest_path) or any(
            change.directory.parent == addon_root for change in self._pack_changes | self._quarantined_changes
        )

    def _bound_wallpaper(self, pet_id: str, form_id: str | None) -> Path | None:
        key = f"{pet_id}:{form_id}" if form_id else pet_id
        value = self._settings.wallpaper_bindings.get(key)
        return Path(value) if value else None

    def _configure_wallpaper_sync(self) -> None:
        settings = self._settings
        owner = settings.wallpaper_owner_instance_id or self.instance_router.primary_instance_id
        self.wallpaper_sync.set_options(settings.wallpaper_sync_enabled, owner if owner in self.instances else None,
                                        settings.wallpaper_restore_on_exit)

    def _wallpaper_context_is_current(self, instance_id: str, pet_id: str, form_id: str | None, generation: int) -> bool:
        pet = self.instances.get(instance_id)
        return (not self._shut_down and not self.storage_migration.is_busy and pet is not None
                and not pet.is_stale(generation) and pet.committed_context == (pet_id, form_id or "", generation))

    def _update_wallpaper_settings(self, **changes) -> None:
        settings = replace(self._settings, **changes)
        if "wallpaper_bindings" in changes:
            self._save_settings(settings)
            self._settings = settings
        else:
            self._apply_preference(settings)
        self._configure_wallpaper_sync()
        if changes.get("wallpaper_sync_enabled") is False:
            self.wallpapers.cancel_official()
        if "wallpaper_bindings" in changes:
            self.wallpaper_sync.refresh()
        self.ui.refresh(force=True)

    def _choose_wallpaper_binding(self, pet: PetInstance, command: MenuCommand) -> None:
        pet_id = pet.pet_id
        form_id = pet.stable_form_id if command.value == "form" else None
        key = f"{pet_id}:{form_id}" if form_id else pet_id
        if command.target == "clear":
            self.wallpaper_sync.cancel_binding_validation()
            bindings = dict(self._settings.wallpaper_bindings)
            bindings.pop(key, None)
            self._update_wallpaper_settings(wallpaper_bindings=bindings)
            return
        generation = pet.generation
        value, _ = QFileDialog.getOpenFileName(
            self.ui.hub or pet.window, "选择本地壁纸", "", "图片 (*.png *.jpg *.jpeg *.webp)",
        )
        if not value or self._shut_down or pet.is_stale(generation):
            return

        def save_binding() -> None:
            if self._shut_down or pet.is_stale(generation):
                return
            bindings = dict(self._settings.wallpaper_bindings)
            bindings[key] = value
            try:
                self._update_wallpaper_settings(wallpaper_bindings=bindings)
            except (OSError, ValueError):
                self.ui._status("无法保存壁纸绑定。")

        self.wallpaper_sync.validate_binding(Path(value), save_binding)

    def _download_wallpaper_command(self, command: MenuCommand) -> None:
        pet = self.instance_router.resolve_target(command.instance_id)
        key = str(command.value or (pet.pet_id if pet else ""))
        legacy = command.kind == "download_wallpaper"
        asset = self.wallpaper_catalog.default_for(key) if legacy else self.wallpaper_catalog.by_id(key)
        if asset is None or self.wallpapers.download_busy or self.storage_migration.is_busy:
            return
        if command.kind == "set_wallpaper_asset":
            intent_id = self.wallpaper_sync.begin_manual_intent()
            if not self.wallpaper_sync.is_manual_intent_current(intent_id):
                return
            self.wallpapers.cancel_official()
            try:
                request = self.wallpapers.start_asset_download(
                    asset, done=partial(self._apply_manual_wallpaper, intent_id=intent_id),
                )
            except Exception:
                self.wallpaper_sync.cancel_manual_intent(intent_id)
                raise
            if not request:
                self.wallpaper_sync.cancel_manual_intent(intent_id)
            return
        if command.target:
            destination = Path(command.target)
        else:
            suffix = asset.extension
            default_dir = QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
            selected, _ = QFileDialog.getSaveFileName(
                self.ui.hub or self.ui.popover or (pet.window if pet else None),
                f"保存 {asset.title}（{asset.resolution}）", str(Path(default_dir) / asset.default_save_name),
                f"{asset.mime_type.split('/')[-1].upper()} 原图 (*{suffix})",
            )
            if not selected or self._shut_down:
                return
            destination = Path(selected)
            if destination.suffix.lower() not in {suffix, Path(asset.filename).suffix.lower()}:
                destination = destination.with_suffix(suffix)
                if destination.exists() and QMessageBox.question(
                    self.ui.hub, "替换已有壁纸？", f"覆盖已有文件 {destination}？",
                    QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No,
                ) != QMessageBox.StandardButton.Yes:
                    return
        if legacy:
            self.wallpapers.start_download(key, destination)
        else:
            self.wallpapers.start_asset_download(asset, destination)

    def _apply_manual_wallpaper(self, wallpaper: VerifiedWallpaper | None, *, intent_id: int | None = None) -> None:
        if self._shut_down:
            return
        sync = self.wallpaper_sync
        if intent_id is not None and not sync.is_manual_intent_current(intent_id):
            return
        if wallpaper is None:
            if intent_id is not None:
                sync.cancel_manual_intent(intent_id)
            return
        sync.set_manual_wallpaper(wallpaper.path, wallpaper.sha256, intent_id=intent_id)

    def _on_wallpaper_exported(self, asset_id: str, request_id: str, saved_path: str) -> None:
        if self._shut_down or os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}:
            return
        asset = self.wallpaper_catalog.by_id(asset_id)
        title = asset.title if asset else "4K 原画壁纸"
        resolution = asset.resolution if asset else "3840×2160"
        pet = self.instance_router.resolve_target()
        parent = self.ui.hub or (pet.window if pet is not None else None)
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(f"{title} 下载完成")
        box.setText(f"{title}（{resolution}）已保存至：\n{saved_path}")
        set_btn = (
            box.addButton("设为桌面壁纸", QMessageBox.ButtonRole.AcceptRole)
            if sys.platform == "win32" and asset is not None
            else None
        )
        open_btn = box.addButton("打开所在目录", QMessageBox.ButtonRole.ActionRole)
        box.addButton("完成", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if self._shut_down:
            return
        clicked = box.clickedButton()
        if set_btn is not None and clicked is set_btn:
            self._apply_manual_wallpaper(VerifiedWallpaper(Path(saved_path), asset.sha256))
        elif clicked is open_btn:
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", str(Path(saved_path).resolve())])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(saved_path).parent)))

    def start(self, *, startup: bool = False) -> None:
        if self._host_started or self._shut_down:
            return
        self._host_started = True
        self._refresh_wallpaper_catalog()
        self.tray.show()
        if self._storage_resolution.fallback_reason:
            self.tray.show_message(PRODUCT_NAME, self._storage_resolution.fallback_reason)
        if self._pet_snapshot.issues:
            self.tray.show_message(
                PRODUCT_NAME,
                f"已忽略 {len(self._pet_snapshot.issues)} 个无效宠物包。",
            )
        for instance in self.instance_router.instances.values():
            instance.start(startup=startup)
        if self._pet_snapshot.previews.has_pending:
            self._preview_warmup.start()
        if self._auto_check_updates and self._settings.auto_update_check_enabled:
            self._update_check_timer.start()
        self._ensure_keyboard_hook()

    def _ensure_keyboard_hook(self) -> None:
        if (not self._host_started or self._shut_down or self._hook_started
                or not self._session_hover_digits_enabled or not self._hook_available):
            return
        try:
            self._publish_input_snapshot()
            self.hook.start()
            self._hook_started = True
        except Exception as error:
            self.logger.exception("Keyboard hook startup failed")
            self._disable_hook_for_session(error)

    def _shutdown_step(self, name: str, action: Callable[[], object], *, check_result: bool = False) -> bool:
        if name in self._shutdown_done:
            return True
        self._shutdown_pending.add(name)
        try:
            result = action()
        except Exception:
            self.logger.exception("Shutdown step failed: %s", name)
            return False
        if check_result and result is False:
            return False
        self._shutdown_pending.discard(name)
        self._shutdown_done.add(name)
        return True

    def _hide_for_shutdown(self, *, hook_deadline: float | None = None) -> None:
        step = self._shutdown_step
        if self.ui.hub is not None:
            step("pending UI edits", self.ui.hub.flush_pending)
        self._shut_down = True
        step("disable input", lambda: self.hook.set_enabled(False))
        step("input snapshot", self._publish_input_snapshot)
        if hook_deadline is not None:
            step("hook", partial(self._stop_hook, hook_deadline))
        for loop in tuple(self._startup_loops):
            step(f"startup loop {id(loop)}", loop.quit)
        step("save timer", self._settings_save_timer.stop)
        step("retirement timer", self._retirement_timer.stop)
        step("preview timer", self._preview_warmup.stop)
        step("update timer", self._update_check_timer.stop)
        step("frame scheduler", self._frame_scheduler.close)
        # A driver can block during window teardown. Let the render lanes
        # wind down in parallel, before the shared shutdown deadline expires.
        step("stop render workers", self.render_resources.begin_shutdown)
        step("wallpaper sync", self.wallpaper_sync.shutdown)
        for pet in tuple(self.instance_router.instances.values()):
            if not step(f"begin {pet.instance_id}", pet.begin_close):
                step(f"hide {pet.instance_id}", pet.window.hide)
        timeout = max(0.0, hook_deadline - monotonic()) if hook_deadline is not None else 0.0
        step("music", partial(self.music.close, timeout=timeout), check_result=True)
        if self.ui.hub is not None:
            step("hub", self.ui.hub.hide)
        step("tray", self.tray.hide)

    def _stop_hook(self, deadline: float) -> None:
        # A failed post can leave a running hook. A failed unhook can leave a
        # handle and callback even after the thread has exited. stop owns both.
        retry_window = 0.1
        for attempt in range(2):
            try:
                if isinstance(self.hook, LowLevelKeyboardHook):
                    remaining = deadline - monotonic()
                    # Retain a short wait for a successful retry even if a
                    # synchronous native call consumed the shared deadline.
                    timeout = max(retry_window, remaining) if attempt else max(0.001, remaining - retry_window)
                    self.hook.stop(timeout=timeout)
                else:
                    self.hook.stop()
                return
            except Exception:
                if attempt:
                    raise
                self.logger.warning("Retrying keyboard hook shutdown", exc_info=True)

    def _disconnect_screens(self) -> None:
        while self._screen_connections:
            QObject.disconnect(self._screen_connections.pop())

    def shutdown(self) -> None:
        if self._shutdown_complete or self._shutdown_running:
            return
        self._shutdown_running = True
        deadline = monotonic() + 1.0
        step = self._shutdown_step
        try:
            self._hide_for_shutdown(hook_deadline=deadline)
            step("screens", self._disconnect_screens)
            step("ui", self.ui.shutdown)
            step("music catalog", partial(self._music_executor.shutdown, wait=False, cancel_futures=True))
            if self._settings_writer is not None:
                step("settings writer", self._settings_writer.close)
            step("settings", self._flush_settings)
            if self._preview_job is not None:
                step("preview", self._preview_job[2].cancel)
            for name, cancel in (
                ("conversation", self.ai_conversation.shutdown),
                ("updates", self.updater.shutdown),
                ("feedback", self.feedback_client.shutdown),
                ("hd packs", self.hd_packs.shutdown),
                ("pet store", self.pet_store.shutdown),
                ("wallpaper download", self.wallpapers.cancel_download),
                ("add-ons", self.addon_packs.shutdown),
                ("music packs", self.music_packs.shutdown),
                ("storage migration", self.storage_migration.stop),
                ("storage usage", self.storage_usage_cache.stop),
            ):
                step(name, cancel)
            if isinstance(self.tray, TrayController):
                step("tray menu", self.tray.menu.deleteLater)
            for pet in tuple(self.instance_router.instances.values()):
                step(f"finish {pet.instance_id}", partial(pet.finish_close, deadline=deadline), check_result=True)
            for pet in tuple(self._retiring_instances):
                step(f"retire {pet.instance_id} {pet.generation}",
                     partial(self._finish_retirement, pet, deadline), check_result=True)
            step("render resources", self.render_resources.shutdown)
            step("wallpapers", partial(self.wallpapers.shutdown, deadline=deadline), check_result=True)
            step("render workers", partial(self.render_resources.wait_for_workers, deadline), check_result=True)
            step("pack retirements", partial(self._voice_files.wait_for_retirements, deadline), check_result=True)
            # A real shell restore and the renderer hand-off can exceed one
            # second. Only this opt-in operation gets time after the UI is gone.
            restore = self._settings.wallpaper_sync_enabled and self._settings.wallpaper_restore_on_exit
            wallpaper_deadline = deadline + (2.0 if restore else 0.0)
            step("wallpaper worker", partial(self.wallpaper_sync.wait_for_shutdown,
                                             max(0.0, wallpaper_deadline - monotonic())), check_result=True)
            self._shutdown_complete = not self._shutdown_pending
            if self._shutdown_pending:
                self.logger.warning("Unfinished shutdown steps: %s", sorted(self._shutdown_pending))
        finally:
            self._shutdown_running = False

    def handle_ipc_command(self, command: str) -> None:
        if command == "activate":
            self.activate()
        elif command == "quit":
            self.request_quit()

    def activate(self, instance_id: str | None = None) -> None:
        if self._shut_down:
            return
        pet = self.instance_router.resolve_target(instance_id)
        if pet is None:
            self.ui.open_hub("gallery")
        else:
            if pet.window.isMinimized():
                pet.window.showNormal()
            else:
                pet.window.show()
            self.instance_router.set_focused(pet.instance_id)
            pet.window.activateWindow()
            pet._refresh_hover_snapshot()
            pet._speak(trigger="greeting", autoplay=True)

    def request_quit(self) -> None:
        if self._shut_down:
            return
        try:
            self._hide_for_shutdown()
            self.ui.close_popover()
        except Exception:
            self.logger.exception("Could not finish hiding the application")
        finally:
            self.qapp.quit()

    @contextmanager
    def _hold_reload_idles(self, instance_ids: tuple[str, ...]) -> Iterator[None]:
        # Keep the affected idle surfaces available for exact rollback while
        # nested Qt loops dispatch other instances and interactive commands.
        previous = self._reload_idles
        self._reload_idles = previous.union(self.instances[key] for key in instance_ids)
        try:
            yield
        finally:
            self._reload_idles = previous

    def _refresh_pets(
        self, *, notify: bool, tier_change: tuple[str, bool | str] | None = None, validate_all: bool = True,
        changed_pet: str | None = None, installed_pack: Path | None = None, force_settings_save: bool = False,
        settings: AppSettings | None = None,
        before_save: Callable[[ReloadPlan], AbstractContextManager[None]] | None = None,
        pack_changes: frozenset[PackFileChange] | None = None,
        installed_addon: str | None = None,
    ) -> bool:
        if self._shut_down or self._retrying_pack_recovery:
            return False
        if notify:
            self._retry_pack_recovery_inventory()
            restored = self._try_restore_configured_storage()
            if restored is not None:
                return restored
        affected = changed_pet or (tier_change[0] if tier_change else None)
        quarantine = frozenset(change.directory for change in self._quarantined_changes)
        if installed_pack in quarantine:
            raise ReloadUnavailable("资源包安装需要恢复。")
        changes = {
            change for change in (self._pack_changes if pack_changes is None else pack_changes)
            if affected is None or change.directory == installed_pack
            or self._pack_change_affects_pet(change.directory, affected)
        }
        if any(not change.finished.is_set() for change in changes):
            if notify:
                self.tray.show_message(PRODUCT_NAME, "灵伴资源正在更新，请稍后刷新。")
            return False
        settings = self._settings if settings is None else settings
        if tier_change is not None:
            settings = self._settings_for_pack_tier(settings, *tier_change)
        instance_ids = tuple(
            pet.instance_id for pet in self.instance_router.instances.values()
            if not pet.is_closing and (
                affected is None or affected in (pet.pet_id, pet.requested_pet_id)
                or any(pet in self._pets_using_pack(change.directory) for change in changes)
            )
        )
        requested = affected or (self.primary_instance.requested_pet_id if self.primary_instance else settings.pet_id)
        previous_snapshot, previous_settings = self._pet_snapshot, self._settings
        inputs = reload_inputs(previous_settings, instance_ids)
        receipt_generation = getattr(self.settings_store, "save_generation", None)
        previous_changes = frozenset(self._pack_changes)
        previous_instances = self._pack_selection_instances()

        pending_directories = PackFileAccess.pending_install_directories()
        if pending_directories and installed_pack is None:
            if notify:
                self.tray.show_message(PRODUCT_NAME, "灵伴资源正在更新，请稍后刷新。")
            return False
        pending = (pending_directories - {installed_pack}) | quarantine
        if installed_pack is not None:
            # Other handoffs stay excluded while they await their own activation
            # or while a downloader has closed admission ahead of a swap.
            pending |= frozenset(change.directory for change in previous_changes if change not in changes)
        allowed_changes = frozenset(changes)
        scan = partial(self._scan_pets, requested, validate_all=validate_all,
                       hd_enabled=settings.hd_pack_pets, uhd_enabled=settings.uhd_pack_pets,
                       excluded_directories=pending)

        def selection_changed() -> bool:
            return (self._shut_down or previous_snapshot is not self._pet_snapshot
                    or reload_inputs(self._settings, instance_ids) != inputs
                    or quarantine != {change.directory for change in self._quarantined_changes}
                    or previous_changes != self._pack_changes
                    or previous_instances != self._pack_selection_instances()
                    or pending_directories != PackFileAccess.pending_install_directories())

        with self._hold_reload_idles(instance_ids), self.render_resources.reloading(affected) as publish_revisions:
            try:
                scanned = self._prepare_pack_media(
                    self._pet_scan_roots(), scan, excluded_directories=pending | self._pack_recovery_pending,
                    allowed_changes=allowed_changes,
                )
            except ReloadUnavailable as error:
                if installed_pack is not None and selection_changed():
                    raise ReloadPreparationStale("灵伴状态在准备期间发生变化。") from error
                if installed_pack is not None or affected is not None:
                    raise
                if notify:
                    self.tray.show_message(PRODUCT_NAME, "灵伴资源正在更新，请稍后刷新。")
                return False
            if selection_changed():
                if installed_pack is not None:
                    raise ReloadPreparationStale("灵伴状态在准备期间发生变化。")
                if notify:
                    self.tray.show_message(PRODUCT_NAME, "灵伴资源正在更新，请稍后刷新。")
                return False
            if self._settings is not previous_settings:
                settings = merge_reload_settings(self._settings, settings, instance_ids)
            snapshot, selected, scanned_catalog = scanned
            if pending and pack_changes is None:
                # Another verifier owns those paths. Keep their committed gallery
                # entries while no reader is allowed to use the pending bytes.
                held = tuple(pet for pet in self._pet_snapshot.pets if (
                    pet.manifest_path.parent.resolve() in pending or any(
                        (self.addon_packs.addon_root / pet.pet_id / addon_id).resolve() in pending
                        for addon_id in pet.installed_addons
                    )
                ))
                held_ids = {pet.pet_id for pet in held}
                if affected in held_ids:
                    raise ReloadUnavailable("灵伴资源正在更新或需要恢复。")
                snapshot = replace(snapshot, pets=(*held, *(pet for pet in snapshot.pets if pet.pet_id not in held_ids)))
                for pet_id in held_ids:
                    preview = self._pet_snapshot.previews.get(pet_id)
                    snapshot.previews.discard(pet_id)
                    if preview is not None:
                        snapshot.previews.capture(pet_id, preview.figure)
                instance_ids = tuple(instance_id for instance_id in instance_ids
                                     if self.instance_router.get(instance_id).pet_id not in held_ids)
                changes = {change for change in changes if change.directory not in pending}
            if selected is None or self._scan_missed_pet(snapshot, requested):
                if installed_pack is not None or affected is not None:
                    raise ReloadUnavailable("无法重新载入当前灵伴资源。")
                if notify:
                    message = ("当前宠物资源暂时无法读取，继续使用当前宠物。" if snapshot.scan_complete
                               else "无法扫描全部宠物目录，继续使用当前宠物。")
                    self.tray.show_message(PRODUCT_NAME, message)
                return False
            if tier_change is not None:
                pet_id, tier = tier_change
                target = snapshot.by_id(pet_id)
                if target is None or target.pack_tier != self._normalize_pack_tier(tier):
                    raise ValueError("无法载入所选资源版本。")
            try:
                plan = prepare_reload(
                    snapshot, instance_ids, host=self, settings=settings, scanned_catalog=scanned_catalog,
                    require_selected=affected is not None, publish_resources=lambda: publish_revisions(snapshot),
                    skip_unchanged=changed_pet is not None and tier_change is None and installed_addon is None,
                    pending_directories=pending_directories, allowed_changes=allowed_changes,
                    validate=(lambda plan: self._prepare_pack_media(frozenset({installed_pack}), partial(
                        self._validate_installed_pack, plan, installed_pack, changed_pet, installed_addon, scanned_catalog,
                    ), allowed_changes=allowed_changes)) if installed_pack is not None else None,
                )
            except ReloadUnavailable:
                if installed_pack is not None or affected is not None:
                    raise
                if notify:
                    self.tray.show_message(PRODUCT_NAME, "当前宠物资源暂时无法读取，继续使用当前宠物。")
                return False
            try:
                # A durable commit during preparation changes the settings
                # evidence used by an install receipt. Revalidate that base.
                if (installed_pack is not None
                        and receipt_generation != getattr(self.settings_store, "save_generation", None)):
                    raise ReloadPreparationStale("安装期间设置文件已变化。")
                commit_reload(
                    plan,
                    save=bool(plan.targets) or plan.settings != self._settings or installed_pack is not None or force_settings_save,
                    before_save=before_save, unblock=lambda: self._unblock_pack_changes(changes),
                )
                self.music.resume_pack_media()
            finally:
                rollback_reload(plan)
        self._after_pet_reload(snapshot, notify=notify)
        return True

    def _pack_selection_instances(self) -> tuple[tuple[PetInstance, int, object, int], ...]:
        return tuple((pet, pet.generation, pet.pack_revision, pet._selection_token)
                     for pet in self.instance_router.instances.values() if not pet.is_closing)

    def _retry_pack_recovery_inventory(self) -> None:
        if not self._pack_recovery_pending or self._retrying_pack_recovery or self.storage_migration.is_busy:
            return
        addon_root = self.addon_packs.addon_root.absolute()
        music_root = self.music_packs.music_packs_root.absolute()
        pack_roots = {root.absolute() for root in (
            self.pet_store.user_pets_root, self.hd_packs.hd_root,
            self.pet_store.hd_root, self.pet_store.uhd_root, music_root, addon_root,
        ) if root is not None}
        coarse = {path for path in self._pack_recovery_pending if path in pack_roots or path.parent == addon_root}
        # A newly reopened namespace gets a metadata-only inventory first.
        # Retry existing leaf guards separately, never a sibling's journal.
        leaves = frozenset(path for path in self._pack_recovery_pending - coarse
                           if path.parent in pack_roots or path.parent.parent == addon_root)
        busy = PackFileAccess.pending_install_directories() | PackFileAccess.retiring_install_directories()
        leaves -= busy | {change.directory for change in self._pack_changes}
        leaves -= {change.directory for change in self._quarantined_changes
                   if any(not barrier.is_set() for barrier in change.release_barriers)}
        if not coarse and not leaves:
            return
        store = self.settings_store
        settings = store.read_install_state() if leaves and isinstance(store, SettingsStore) else None

        def recover() -> set[Path]:
            blocked = set()
            rolled_back_absent: set[Path] = set()
            for root in coarse:
                nested = is_valid_pet_id if root == addon_root else None
                blocked.update(inspect_pack_recovery_artifacts(root, child_namespace=nested))
            modular = frozenset(path for path in leaves if path.parent == music_root or path.parent.parent == addon_root)
            if modular:
                blocked.update(cleanup_modular_pack_staging(
                    addon_root, music_root, settings=settings, remove_temp=False, only=modular,
                    rolled_back_absent=rolled_back_absent,
                ))
            for root in {path.parent for path in leaves - modular}:
                blocked.update(cleanup_previous_packs(
                    root, settings=settings, only=leaves, rolled_back_absent=rolled_back_absent,
                ))
            for path in leaves:
                try:
                    if path.parent in blocked or (path not in rolled_back_absent and not checked_directory(path).is_dir()):
                        blocked.add(path)
                except (OSError, ValueError):
                    blocked.add(path)
            return blocked

        self._retrying_pack_recovery = True
        try:
            blocked = self._startup_media(recover)
        finally:
            self._retrying_pack_recovery = False
        recovered = (coarse | leaves) - blocked
        self._pack_recovery_pending = (self._pack_recovery_pending - recovered) | blocked
        released = {change for change in self._quarantined_changes if change.directory in recovered}
        self.render_resources.reopen_directories(released)
        self._quarantined_changes.difference_update(released)
        if any(path == music_root or path.parent == music_root for path in recovered):
            self._reload_music_library()

    def _validate_installed_pack(
        self, plan: ReloadPlan, directory: Path, pet_id: str | None, addon_id: str | None = None,
        scanned_catalog: AnimationCatalog | None = None,
    ) -> None:
        definition = plan.snapshot.by_id(pet_id) if pet_id is not None else None
        if addon_id is not None:
            if definition is None or addon_id not in definition.installed_addons:
                raise ValueError("无法载入新安装的灵伴扩展资源。")
            return
        if any(target.definition.manifest_path.parent.resolve() == directory for target in plan.targets):
            return
        # The inspected revision includes the parsed definition and asset stamps.
        if (definition is not None and scanned_catalog is not None and scanned_catalog.pet_id == pet_id
                and scanned_catalog.manifest_path == definition.manifest_path
                and definition.manifest_path.parent.resolve() == directory
                and plan.snapshot.matches_revision(definition, scanned_catalog.source_revision())
                and scanned_catalog.source_revision().sources_match()):
            catalog = scanned_catalog
        else:
            # An inactive tier still needs its own opening-frame validation.
            definition = PetRegistry._load_definition(directory, is_bundled=False)
            if definition.pet_id != pet_id:
                raise ValueError("新安装的资源包与所选灵伴不匹配。")
            catalog = self._catalog_loader(definition)
        idle = catalog.idle_action_for(catalog.default_form)
        frame = catalog.rendered_frame(idle, 0, plan.settings.effects_quality)
        if frame.image.isNull() or catalog.icon_image().isNull():
            raise ValueError(f"{pet_id} 的首帧或预览无法解码。")

    def _after_pet_reload(self, snapshot: PetRegistrySnapshot, *, notify: bool) -> None:
        for pet in self.instance_router.instances.values():
            if pet.migrated_missing_pet_id is not None and snapshot.by_id(pet.migrated_missing_pet_id):
                pet.migrated_missing_pet_id = None
        if isinstance(self.settings_store, SettingsStore):
            self.settings_store.pet_snapshot = snapshot
        try:
            if self._host_started and snapshot.previews.has_pending:
                self._preview_warmup.start()
            self.ui.reanchor_popover()
            if notify:
                message = f"已发现 {len(snapshot.pets)} 只可用宠物。"
                if snapshot.issues:
                    message += f" 已忽略 {len(snapshot.issues)} 个无效宠物包。"
                self.tray.show_message(PRODUCT_NAME, message)
        except Exception:
            self.logger.exception("Could not refresh pack selection UI after commit")

    def _open_user_pet_directory(self) -> None:
        root = self.pet_registry.user_root
        if root is None:
            self.tray.show_message(PRODUCT_NAME, "当前版本没有可写的用户宠物目录。")
            return
        root.mkdir(parents=True, exist_ok=True)
        if self._open_pet_directory(root) is False:
            self.tray.show_message(PRODUCT_NAME, "无法打开宠物目录。")

    def _forbidden_storage_roots(self) -> tuple[Path, ...]:
        roots = [self._local_data_dir, resource_root()]
        if getattr(sys, "frozen", False):
            roots.append(Path(sys.executable).resolve().parent)
        return tuple(roots)

    def active_storage_root(self) -> Path:
        user_root = getattr(self.pet_registry, "user_root", None)
        if user_root is not None and user_root.name == "pets":
            return user_root.parent
        return self._storage_resolution.active_root

    @property
    def storage_fallback_reason(self) -> str:
        return self._storage_resolution.fallback_reason

    @property
    def is_custom_storage(self) -> bool:
        return bool(self._settings.pack_storage_dir.strip()) or self._storage_resolution.is_custom

    def _storage_measurement_changed(self) -> None:
        self._storage_measured_at = monotonic()

    def storage_usage(self) -> StorageUsage:
        """Share one recent background inventory between prompt and preflight."""
        cache = self.storage_usage_cache
        root = self.active_storage_root()
        if cache.root != root or (cache.measurement is not None and monotonic() - self._storage_measured_at > 30):
            cache.invalidate(root)
        if cache.measurement is None and not self._shut_down:
            loop = QEventLoop(self._host_root)
            # A disconnected drive must not leave the prompt waiting forever.
            timeout = QTimer(loop)
            timeout.setSingleShot(True)
            timeout.timeout.connect(loop.quit)
            timeout.start(10_000)
            connection = cache.changed.connect(loop.quit)
            self._startup_loops.add(loop)
            try:
                cache.request()
                while (cache.measurement is None and not self._shut_down
                       and cache.root == root and timeout.isActive()):
                    loop.exec()
            finally:
                self._startup_loops.discard(loop)
                QObject.disconnect(connection)
                loop.deleteLater()
        if self._shut_down or self.active_storage_root() != root or cache.root != root:
            raise ValueError("资源目录已变化，请重试。")
        if cache.measurement is None or cache.measurement.usage is None:
            raise ValueError("无法统计当前目录的资源占用。")
        return cache.measurement.usage

    def _invalidate_storage_usage(self, *_args) -> None:
        if self.storage_migration.state.phase != "switching":
            self.storage_usage_cache.invalidate(self.active_storage_root())

    def _open_storage_directory(self) -> None:
        root = self.active_storage_root()
        root.mkdir(parents=True, exist_ok=True)
        if self._open_pet_directory(root) is False:
            self.tray.show_message(PRODUCT_NAME, "无法打开资源存储目录。")

    def _confirm_large_install(self, destination: Path, download_bytes: int | None, is_update: bool) -> bool | DeferredInstall:
        if self._shut_down or self.storage_migration.is_busy or self._large_install_prompt_open:
            return False
        if download_bytes is not None and download_bytes < self._large_install_threshold_bytes:
            return True
        try:
            root = self.active_storage_root().resolve()
            default_root = self._default_storage_root.resolve()
            target = destination.resolve()
        except (OSError, RuntimeError) as error:
            self.ui._status(f"无法确认资源存储目录：{error}")
            return False
        if root != default_root or not target.is_relative_to(root) or not is_c_drive(target):
            return True
        root_key = os.path.normcase(str(root))
        if root_key in self._settings.confirmed_large_install_roots:
            return True

        try:
            existing = next((path for path in (target, *target.parents) if path.is_dir()), root)
            free = format_storage_size(shutil.disk_usage(existing).free)
        except OSError:
            free = "无法读取"
        primary = self.primary_instance
        parent = self.ui.hub or (primary.window if primary is not None else None)
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("确认下载大型资源包")
        box.setTextFormat(Qt.TextFormat.PlainText)
        operation = "更新" if is_update else "下载"
        size = "未知" if download_bytes is None else format_storage_size(download_bytes)
        box.setText(f"此{operation}将使用 C 盘的默认资源目录。")
        box.setInformativeText(
            f"资源目录：{root}\n"
            f"压缩下载大小：{size}\n"
            f"所在磁盘可用空间：{free}\n\n"
            "安装时还需要解压空间。继续下载后，此目录将记住您的选择。"
        )
        proceed = box.addButton("继续下载", QMessageBox.ButtonRole.AcceptRole)
        change = box.addButton("先改到其他盘", QMessageBox.ButtonRole.ActionRole)
        cancel = box.addButton("取消", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)

        self._large_install_prompt_open = True
        try:
            box.exec()
            if self._shut_down or self.storage_migration.is_busy:
                return False
            chosen = box.clickedButton()
            if chosen is proceed:
                try:
                    if self.active_storage_root().resolve() != root or destination.resolve() != target:
                        # Re-resolve the install request before recording approval for a destination.
                        return True
                except (OSError, RuntimeError):
                    return False
                settings = replace(
                    self._settings,
                    confirmed_large_install_roots=self._settings.confirmed_large_install_roots | {root_key},
                )
                try:
                    self._save_settings(settings)
                except OSError:
                    self.logger.warning("Could not save large install confirmation", exc_info=True)
                else:
                    self._settings = settings
                return True
            if chosen is change:
                return DeferredInstall(self._change_storage_for_install)
            return False
        finally:
            self._large_install_prompt_open = False

    def _change_storage_for_install(self, retry: Callable[[], object]) -> None:
        self._large_install_prompt_open = True
        try:
            switched = self._prompt_change_storage_directory()
        except (OSError, RuntimeError, ValueError) as error:
            self.ui._status(str(error))
            return
        finally:
            self._large_install_prompt_open = False
        if not switched:
            return
        state = self.storage_migration.state
        if state.target_root is None:
            return
        if self.storage_migration.is_busy:
            self._install_after_storage_switch = (state.target_root, retry)
        elif state.phase == "done":
            self._retry_install_after_storage_switch(state.target_root, retry)

    def _retry_install_after_storage_switch(self, target: Path, retry: Callable[[], object]) -> None:
        def retry_current() -> None:
            if self._shut_down or self.storage_migration.is_busy:
                return
            try:
                root = self.active_storage_root().resolve()
            except (OSError, RuntimeError) as error:
                self.ui._status(f"无法确认资源存储目录：{error}")
                return
            if root == target:
                retry()

        QTimer.singleShot(0, self._host_root, retry_current)

    def _prompt_change_storage_directory(self, explicit_target: object = None) -> bool:
        primary = self.primary_instance
        parent = self.ui.hub or (primary.window if primary is not None else None)
        self._check_storage_switch_available()
        if explicit_target:
            selected = str(explicit_target)
        else:
            selected = QFileDialog.getExistingDirectory(
                parent,
                "选择灵宠资源存储目录",
                str(self.active_storage_root()),
            )
        if not selected:
            return False
        usage = self.storage_usage()
        migrate_existing = False
        if usage.pack_count or usage.wallpaper_bytes:
            answer = QMessageBox.question(
                parent,
                "迁移已下载的资源",
                f"当前目录含 {usage.pack_count} 个资源包，壁纸缓存占用 {format_storage_size(usage.wallpaper_bytes)}。\n\n"
                "是否将这些资源迁移到新目录？\n"
                "· 选择「是」：后台复制到新目录并清理旧目录（失败自动回滚）\n"
                "· 选择「否」：仅切换存储路径，保留旧目录中的文件",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return False
            migrate_existing = answer == QMessageBox.StandardButton.Yes
        return self.switch_pack_storage(Path(selected), migrate_existing=migrate_existing)

    def _prompt_reset_storage_directory(self) -> None:
        if not self.is_custom_storage:
            return
        primary = self.primary_instance
        parent = self.ui.hub or (primary.window if primary is not None else None)
        self._check_storage_switch_available()
        if self.active_storage_root().resolve() == self._default_storage_root.resolve():
            self.switch_pack_storage(None, migrate_existing=False)
            return
        usage = self.storage_usage()
        migrate_existing = False
        if usage.pack_count or usage.wallpaper_bytes:
            answer = QMessageBox.question(
                parent,
                "恢复默认存储路径",
                f"是否将 {usage.pack_count} 个资源包和 {format_storage_size(usage.wallpaper_bytes)} 壁纸缓存迁回默认目录？\n"
                f"默认目录：{self._default_storage_root}",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return
            migrate_existing = answer == QMessageBox.StandardButton.Yes
        self.switch_pack_storage(None, migrate_existing=migrate_existing)

    def _storage_downloads_active(self) -> bool:
        return (self.pet_store.is_busy or self.hd_packs.is_busy or self.addon_packs.is_busy
                or self.music_packs.is_busy or self.wallpapers.busy
                or bool(PackFileAccess.retiring_install_directories()))

    def _check_storage_switch_available(self) -> None:
        if self._shut_down:
            raise ValueError("应用正在退出。")
        if self.storage_migration.is_busy:
            raise ValueError("正在迁移灵宠资源包，请稍候完成。")
        if self._storage_downloads_active():
            raise ValueError("当前有资源正在下载中，请等待下载完成或取消后再更改存储路径。")
        if self._retrying_pack_recovery or any(not change.finished.is_set() for change in self._pack_changes):
            raise ValueError("正在更新灵宠资源包，请稍候完成。")

    def _try_restore_configured_storage(self) -> bool | None:
        if (not self.storage_fallback_reason or self.storage_migration.is_busy
                or self._storage_downloads_active()):
            return None
        resolution = resolve_pack_storage(
            self._settings.pack_storage_dir, self._default_storage_root,
            forbidden_roots=self._forbidden_storage_roots(),
        )
        if resolution.fallback_reason or not resolution.is_custom:
            return None
        if resolution.active_root == self.active_storage_root().resolve():
            self._storage_resolution = resolution
            return None
        try:
            return self.switch_pack_storage(resolution.active_root, migrate_existing=False)
        except (OSError, ValueError):
            self.logger.warning("Could not restore the configured pack storage path", exc_info=True)
            return None

    def switch_pack_storage(self, target_root: Path | None, *, migrate_existing: bool) -> bool:
        self._require_gui_thread()
        self._check_storage_switch_available()

        current_root = self.active_storage_root().resolve()
        dest = self._default_storage_root.resolve() if target_root is None else Path(target_root)
        protected_roots = (current_root, dest.resolve()) if migrate_existing else (dest.resolve(),)
        if any(path.is_relative_to(root) for path in self._pack_recovery_pending for root in protected_roots):
            self._retry_pack_recovery_inventory()
            self._check_storage_switch_available()
        if any(path.is_relative_to(root) or root.is_relative_to(path)
               for path in self._pack_recovery_pending for root in protected_roots):
            raise ValueError("资源目录中有尚待恢复的安装，已保留原目录和备份。")

        if target_root is None and current_root == dest:
            updated = replace(self._settings, pack_storage_dir="")
            previous_resolution = self._storage_resolution
            self._storage_resolution = StorageResolution(
                configured_dir="",
                active_root=dest,
                default_root=dest,
                is_custom=False,
            )
            try:
                if not self._refresh_pets(notify=False, validate_all=True, force_settings_save=True, settings=updated):
                    raise ValueError("无法从默认存储路径载入灵伴。")
            except BaseException:
                self._storage_resolution = previous_resolution
                raise
            self.ui.refresh(force=True)
            self.ui._status("已恢复默认资源存储路径。")
            return True

        required = self.storage_usage().total_bytes if migrate_existing else 0
        self._check_storage_switch_available()
        validated = validate_target_storage_dir(
            dest,
            current_root,
            forbidden_roots=self._forbidden_storage_roots(),
            required_bytes=required,
        )
        return self.storage_migration.start_switch(
            current_root,
            validated,
            migrate_existing=migrate_existing,
        )

    def _prepare_storage_switch(self, source: Path, target: Path) -> tuple[PackFileChange, ...]:
        from .storage_service import STORAGE_SUBDIRS

        if any(not change.finished.is_set() for change in self._pack_changes):
            raise ValueError("正在更新灵宠资源包，请稍候完成。")
        directories = tuple(root / subdir for root in (source, target) for subdir in STORAGE_SUBDIRS)
        addon_root = self.addon_packs.addon_root
        if addon_root in directories:
            # Voice or music overlays can leave the base atlas revision unchanged.
            directories += tuple(dict.fromkeys(
                directory for pet in self.instances.values()
                if (directory := addon_root / pet.pet_id).is_dir()
            ))
        changes = tuple(PackFileChange(directory) for directory in directories)
        previous_resolution = self._storage_resolution
        previous_tracks = self.music.builtin_tracks
        previous_track, previous_owner = self.music.current_track, self.music.owner
        previous_paused = self.music.paused
        preview_was_active = self._preview_warmup.isActive()
        registry_addon_root = self.pet_registry.addon_root
        restore_roots = (
            partial(self.pet_registry.set_storage_roots, self.pet_registry.user_root, self.pet_registry.hd_root,
                    self.pet_registry.uhd_root, registry_addon_root),
            partial(self.hd_packs.set_hd_root, self.hd_packs.hd_root),
            partial(self.pet_store.set_storage_roots, self.pet_store.user_pets_root,
                    self.pet_store.hd_root, self.pet_store.uhd_root),
            partial(self.addon_packs.set_addon_root, self.addon_packs.addon_root),
            partial(self.music_packs.set_music_packs_root, self.music_packs.music_packs_root),
            partial(self.wallpapers.set_storage_root, self.active_storage_root()),
        )

        def rollback() -> None:
            try:
                if self._storage_resolution is not previous_resolution:
                    for restore_root in restore_roots:
                        restore_root()
                    if registry_addon_root is None and isinstance(self.pet_registry, PetRegistry):
                        self.pet_registry.addon_root = None
                    self._storage_resolution = previous_resolution
                self.music.set_builtin_tracks(previous_tracks)
            finally:
                for change in changes:
                    change.rolled_back = True
                    change.finished.set()
                if self._shut_down:
                    self._unblock_pack_changes(changes)
                else:
                    self._restore_pack_changes(set(changes))
                    if preview_was_active:
                        self._preview_warmup.start()
            if (not self._shut_down and previous_track is not None and previous_owner is not None
                    and previous_owner.kind == "manual" and self.music.current_track is None):
                if self.music.play_track(previous_track.id) and previous_paused:
                    self.music.toggle_paused()

        self._storage_switch_rollback = rollback
        self._storage_switch_changes = frozenset(changes)
        self._preview_warmup.stop()
        for change in changes:
            self._release_pack_media(change)
        self._music_scan = None
        # Prevent the picker from reopening a track from either changing root.
        self.music.set_builtin_tracks(
            track for track in previous_tracks
            if not any(track.file.is_relative_to(directory) for directory in directories)
        )
        return changes

    def _rollback_storage_switch(self) -> None:
        rollback = getattr(self, "_storage_switch_rollback", None)
        self._storage_switch_rollback = None
        self._storage_switch_changes = frozenset()
        if rollback is not None:
            rollback()

    def _commit_storage_switch(
        self,
        source: Path,
        target: Path,
        migrate_existing: bool,
        packs: list[tuple[str, str, Path]],
        staging: Path | None,
    ) -> None:
        del source, migrate_existing, packs, staging
        default_root = self._default_storage_root.resolve()
        is_custom = target != default_root
        resolution = StorageResolution(str(target) if is_custom else "", target, default_root, is_custom)
        self._storage_resolution = resolution
        self.pet_registry.set_storage_roots(
            resolution.user_pets_root, resolution.hd_root, resolution.uhd_root, resolution.addon_root,
        )
        self.hd_packs.set_hd_root(resolution.hd_root)
        self.pet_store.set_storage_roots(resolution.user_pets_root, resolution.hd_root, resolution.uhd_root)
        self.addon_packs.set_addon_root(resolution.addon_root)
        self.music_packs.set_music_packs_root(resolution.music_packs_root)
        self.wallpapers.set_storage_root(resolution.active_root)
        catalog = load_available_music_library_async(
            self._music_executor, resolution.music_packs_root, excluded_directories=self._pack_recovery_pending,
        )
        self.music.set_builtin_tracks(self._startup_media(catalog.result))

        changes = self._storage_switch_changes
        for change in changes:
            change.finished.set()
        settings = replace(self._settings, pack_storage_dir=resolution.configured_dir)
        if not self._refresh_pets(
            notify=False, validate_all=True, force_settings_save=True, settings=settings, pack_changes=changes,
        ):
            raise ValueError("无法从新存储路径载入灵伴。")
        self._storage_switch_rollback = None
        self._storage_switch_changes = frozenset()

    def _on_storage_migration_completed(self, ok: bool, message: str) -> None:
        pending_install = self._install_after_storage_switch
        self._install_after_storage_switch = None
        if self._shut_down:
            return
        if ok:
            self._invalidate_storage_usage()
            self._refresh_wallpaper_catalog()
        self.ui.refresh(force=True)
        self.ui._status(message)
        if not ok:
            self.tray.show_message(PRODUCT_NAME, message)
        elif pending_install is not None:
            self._retry_install_after_storage_switch(*pending_install)

    def _refresh_wallpaper_catalog(self) -> None:
        if QGuiApplication.platformName() not in {"offscreen", "minimal"} or self._settings.wallpaper_sync_enabled:
            self.wallpapers.refresh_catalog()

    def _hook_failed(self, message: str) -> None:
        if self._shut_down:
            return
        error = getattr(self.hook, "last_error", None) or message
        self.logger.error("Keyboard hook failed: %s", error)
        self._disable_hook_for_session(error)

    def _disable_hook_for_session(self, error: object) -> None:
        del error
        self._hook_available = False
        self._session_hover_digits_enabled = False
        for pet in self.instance_router.instances.values():
            pet._sync_gaze_timer()
        self.ui.refresh()
        try:
            self.hook.set_enabled(False)
        except Exception:
            self.logger.exception("Could not disable failed keyboard hook")
        if not self._hook_notification_shown:
            self._hook_notification_shown = True
            try:
                self.tray.show_message(
                    PRODUCT_NAME,
                    "数字快捷键暂时不可用，其他功能仍可正常使用。",
                )
            except Exception:
                self.logger.exception("Could not show keyboard-hook failure notification")

    def _hook_hit_test(self) -> bool:
        """Run on the hook thread; deliberately touches no Qt or QWidget state."""
        primary = self.primary_instance
        return bool(primary and not primary.is_closing
                    and not self.ui.focus_blocks_digits and primary.hover_snapshot.hit_test())

    def _screen_added(self, screen: object) -> None:
        self._connect_screen(screen)
        self._screen_geometry_changed()

    def _screen_removed(self, screen: object) -> None:
        del screen
        self.ui.close_popover()
        QTimer.singleShot(0, self._screen_geometry_changed)

    def _connect_screen(self, screen: object) -> None:
        self._screen_connections.append(screen.availableGeometryChanged.connect(self._screen_geometry_changed))

    def _screen_geometry_changed(self, *args) -> None:
        for pet in self.instance_router.instances.values():
            if not pet.is_closing:
                pet._recover_window_visibility()

    def _warm_next_preview(self) -> None:
        if self._shut_down:
            return
        previews = self._pet_snapshot.previews
        if self._preview_job is not None:
            store, pending, result = self._preview_job
            if not result.done():
                return
            self._preview_job = None
            if store is previews and not result.cancelled() and not self._preview_blocked(pending):
                try:
                    image = result.result()
                except Exception:
                    self.logger.exception("Could not warm preview for %s", pending.source.pet_id)
                    image = None
                store.finish_pending(pending, image)
                self.ui.notify_preview_ready(pending.source.pet_id)
        pending = previews.next_pending()
        if pending is None:
            self._preview_warmup.stop()
        elif not self._preview_blocked(pending):
            result = Future()
            self._preview_job = previews, pending, result

            def load_preview() -> None:
                if result.set_running_or_notify_cancel():
                    try:
                        result.set_result(prepare_pending_preview(pending, pending.load_icon()))
                    except Exception as error:
                        result.set_exception(error)

            try:
                self.render_resources.schedule(result, load_preview, strip=False, priority=3)
            except Exception:
                result.cancel()
                self._preview_job = None
                self.logger.exception("Could not schedule preview for %s", pending.source.pet_id)

    @staticmethod
    def _preview_in_directory(pending: _PendingPreview, directory: Path) -> bool:
        return any(path_in_pack(path, directory) for path in (pending.source.manifest, pending.source.atlas))

    def _preview_blocked(self, pending: _PendingPreview) -> bool:
        return any(self._preview_in_directory(pending, change.directory)
                   for change in self._pack_changes | self._quarantined_changes)

    @staticmethod
    def _normalize_pack_tier(value: object) -> str:
        if isinstance(value, bool):
            return "hd" if value else "standard"
        text = str(value).strip().lower()
        if text == "default":
            return "standard"
        if text not in {"standard", "hd", "uhd"}:
            raise ValueError(f"unsupported pack tier: {value}")
        return text

    def _set_hd_pack_mode(self, pet_id: str, enable_hd: bool | str) -> None:
        self._set_pack_tier(pet_id, self._normalize_pack_tier(enable_hd))

    def _set_pack_tier(self, pet_id: str, tier: str) -> None:
        if not is_valid_pet_id(pet_id):
            raise ValueError("invalid pet_id")
        if self.storage_migration.is_busy:
            return
        target_tier = self._normalize_pack_tier(tier)
        if target_tier == "uhd" and not self._has_uhd_pack(pet_id):
            raise ValueError("尚未下载该灵伴的超清资源包。")
        if target_tier == "hd" and not self._has_hd_pack(pet_id):
            raise ValueError("尚未下载该灵伴的高清资源包。")
        if target_tier == "standard" and not self._has_standard_pack(pet_id):
            return
        self._refresh_pets(notify=False, tier_change=(pet_id, target_tier), validate_all=False)

    def _settings_for_pack_tier(self, settings: AppSettings, pet_id: str, tier: bool | str) -> AppSettings:
        target = self._normalize_pack_tier(tier)
        hd = settings.hd_pack_pets - {pet_id}
        uhd = settings.uhd_pack_pets - {pet_id}
        if target == "hd":
            hd |= {pet_id}
        elif target == "uhd":
            uhd |= {pet_id}
        return replace(settings, hd_pack_pets=hd, uhd_pack_pets=uhd)

    def _save_tier_preference(self, pet_id: str, tier: str) -> None:
        updated = self._settings_for_pack_tier(self._settings, pet_id, tier)
        if updated != self._settings:
            self._save_settings(updated)
            self._settings = updated

    def _save_hd_preference(self, pet_id: str, enable_hd: bool) -> None:
        self._save_tier_preference(pet_id, "hd" if enable_hd else "standard")

    def _bundled_pet_directory(self, pet_id: str) -> Path:
        return getattr(self.pet_registry, "bundled_root", resource_root() / "pets") / pet_id

    def _has_standard_pack(self, pet_id: str) -> bool:
        return ((self._bundled_pet_directory(pet_id) / _MANIFEST_NAME).is_file()
                or self.pet_store.is_standard_installed(pet_id))

    def _has_hd_pack(self, pet_id: str) -> bool:
        if self.pet_store.is_hd_installed(pet_id) or self.hd_packs.is_installed(pet_id):
            return True
        hd_root = getattr(self.pet_registry, "hd_root", None)
        return hd_root is not None and (hd_root / pet_id / _MANIFEST_NAME).is_file()

    def _has_uhd_pack(self, pet_id: str) -> bool:
        if self.pet_store.is_uhd_installed(pet_id):
            return True
        uhd_root = getattr(self.pet_registry, "uhd_root", None)
        return uhd_root is not None and (uhd_root / pet_id / _MANIFEST_NAME).is_file()

    def _fallback_order_without(self, pet_id: str, removed_tier: str) -> tuple[str, ...]:
        order = {
            "uhd": ("hd", "standard"),
            "hd": ("uhd", "standard"),
            "standard": ("uhd", "hd"),
        }[removed_tier]
        checks = {
            "uhd": self._has_uhd_pack,
            "hd": self._has_hd_pack,
            "standard": self._has_standard_pack,
        }
        return tuple(candidate for candidate in order if checks[candidate](pet_id))

    def _remove_pack_selection(
        self, pet_id: str, directories: tuple[Path, ...], tier: str | None, on_removed: Callable[[], None],
        *, addon_only: bool = False,
    ) -> None:
        if not directories:
            return
        try:
            checks = {
                directory: PackRemovalCheck.capture(
                    directory, ADDON_MANIFEST_NAME if directory.parent == self.addon_packs.addon_root / pet_id
                    else _MANIFEST_NAME,
                )
                for directory in directories
            }
        except (OSError, ValueError) as error:
            self.logger.warning("Could not confirm pack removal for %s: %s", pet_id, error)
            self.ui._status(f"删除资源包失败：{error}")
            return
        excluded = frozenset(directory.resolve() for directory in directories)
        if excluded & self._pack_recovery_pending:
            return
        if any(not change.finished.is_set() and (
            change.directory in excluded or self._pack_change_affects_pet(change.directory, pet_id)
        ) for change in self._pack_changes):
            return
        changes = {PackFileChange(directory) for directory in excluded}

        def complete_when_drained() -> None:
            if self._shut_down:
                self._unblock_pack_changes(changes)
                return
            if any(not barrier.is_set() for change in changes for barrier in change.release_barriers):
                QTimer.singleShot(10, complete_when_drained)
                return
            try:
                committed = self._commit_pack_removal(pet_id, checks, tier, excluded, changes, addon_only=addon_only)
            except (OSError, RuntimeError, ValueError) as error:
                if isinstance(error, _RemovalRecoveryRequired):
                    for change in changes:
                        if change.directory in error.directories:
                            change.outcome = "recovery_required"
                self._restore_pack_changes(changes)
                self.logger.warning("Could not remove pack for %s: %s", pet_id, error)
                self.ui._status(f"删除资源包失败：{error}")
                return
            if committed:
                self._invalidate_storage_usage()
                on_removed()
            else:
                self._restore_pack_changes(changes)

        try:
            for change in changes:
                self._release_pack_media(change)
        except Exception:
            self._restore_pack_changes(changes)
            raise
        complete_when_drained()

    def _commit_pack_removal(
        self, pet_id: str, checks: dict[Path, PackRemovalCheck], tier: str | None,
        excluded: frozenset[Path], changes: set[PackFileChange], *, addon_only: bool,
    ) -> bool:
        affected = {pet.instance_id for directory in excluded for pet in self._pets_using_pack(directory)}
        if tier is None and not addon_only:
            affected.update(pet.instance_id for pet in self.instance_router.instances.values()
                            if pet.requested_pet_id == pet_id)
        instance_ids = tuple(instance_id for instance_id in self.instance_router.instances if instance_id in affected)
        selected_tier = ("uhd" if pet_id in self._settings.uhd_pack_pets else
                         "hd" if pet_id in self._settings.hd_pack_pets else "standard")
        if addon_only or (tier is not None and tier != selected_tier and not instance_ids):
            choices = ((pet_id, None),)
        else:
            alternatives = self._fallback_order_without(pet_id, tier) if tier is not None else ()
            if tier == "standard" and (self._bundled_pet_directory(pet_id) / _MANIFEST_NAME).is_file():
                alternatives = ("standard", *alternatives)
            choices = tuple((pet_id, candidate) for candidate in alternatives)
            if pet_id != DEFAULT_PET_ID:
                choices = (*choices, (DEFAULT_PET_ID, "standard"))

        def remove(_: ReloadPlan) -> AbstractContextManager[None]:
            store = self.settings_store
            return quarantine_pack_directories(
                tuple(checks), checks=checks, settings_store=store if isinstance(store, SettingsStore) else None,
            )

        with self.render_resources.reloading(None if tier is None else pet_id) as publish_revisions:
            for replacement, fallback in choices:
                previous_snapshot, previous_settings = self._pet_snapshot, self._settings
                previous_changes = frozenset(self._pack_changes)
                previous_instances = self._pack_selection_instances()
                settings = self._settings if fallback is None else self._settings_for_pack_tier(
                    self._settings, pet_id, fallback,
                )

                def scan_fallback():
                    snapshot, _, scanned = self._scan_pets(
                        replacement, hd_enabled=settings.hd_pack_pets, uhd_enabled=settings.uhd_pack_pets,
                        excluded_directories=excluded,
                    )
                    definition = snapshot.by_id(replacement)
                    if not snapshot.scan_complete or (fallback is not None and definition is None):
                        return None
                    if replacement == pet_id and fallback is not None and definition.pack_tier != fallback:
                        return None
                    if not instance_ids and fallback is not None and definition is not None:
                        catalog = scanned or self._catalog_loader(definition)
                        idle = catalog.idle_action_for(catalog.default_form)
                        if catalog.rendered_frame(idle, 0, settings.effects_quality).image.isNull():
                            raise ValueError("无法读取备用灵伴的首帧。")
                    return snapshot, scanned

                if PackFileAccess.pending_install_directories():
                    return False
                try:
                    result = self._prepare_pack_media(
                        self._pet_scan_roots(), scan_fallback,
                        excluded_directories=excluded | self._pack_recovery_pending,
                    )
                except (OSError, ValueError) as error:
                    self.logger.warning("Could not validate uninstall fallback for %s: %s", pet_id, error)
                    continue
                if (previous_snapshot is not self._pet_snapshot or previous_settings != self._settings
                        or previous_changes != self._pack_changes
                        or previous_instances != self._pack_selection_instances()
                        or PackFileAccess.pending_install_directories()):
                    return False
                if result is None:
                    continue
                snapshot, scanned = result
                try:
                    plan = prepare_reload(
                        snapshot, instance_ids, host=self, settings=settings, scanned_catalog=scanned,
                        replacement_id=replacement, require_selected=True, publish_resources=lambda: publish_revisions(snapshot),
                    )
                except ReloadUnavailable as error:
                    self.logger.warning("Could not load uninstall fallback for %s: %s", pet_id, error)
                    continue
                try:
                    commit_reload(
                        plan, before_save=remove,
                        unblock=lambda: self._unblock_pack_changes(changes),
                    )
                    self.music.resume_pack_media()
                finally:
                    rollback_reload(plan)
                self._after_pet_reload(snapshot, notify=False)
                return True
        return False

    def _remove_hd_pack(self, pet_id: str) -> None:
        if self.storage_migration.is_busy or not is_valid_pet_id(pet_id):
            return
        self.hd_packs.cancel_download(pet_id)
        directory = self.hd_packs.hd_root / pet_id
        if directory.is_dir():
            self._remove_pack_selection(pet_id, (directory,), "hd", partial(self.hd_packs.record_pack_removed, pet_id))

    def _remove_store_variant(self, pet_id: str, tier: str) -> None:
        if self.storage_migration.is_busy or not is_valid_pet_id(pet_id) or tier not in {"standard", "hd", "uhd"}:
            return
        self.pet_store.cancel_download(pet_id, tier)
        if tier == "hd":
            self.hd_packs.cancel_download(pet_id)
        if not self.pet_store.is_installed(pet_id, tier):
            return
        directory = self.pet_store._root_for(tier) / pet_id
        def record_removed() -> None:
            self.pet_store.record_variant_removed(pet_id, tier)
            if tier == "hd" and directory == self.hd_packs.hd_root / pet_id:
                self.hd_packs.record_pack_removed(pet_id)

        self._remove_pack_selection(pet_id, (directory,), tier, record_removed)

    def _remove_store_pet(self, pet_id: str) -> None:
        if self.storage_migration.is_busy or not is_valid_pet_id(pet_id) or self._bundled_pet_directory(pet_id).exists():
            return
        self.hd_packs.cancel_download(pet_id)
        self.pet_store.cancel_download(pet_id)
        tiers = tuple(tier for tier in ("standard", "hd", "uhd") if self.pet_store.is_installed(pet_id, tier))
        addon_dirs = discover_pet_addon_dirs(self.addon_packs.addon_root, pet_id)
        if any(self.addon_packs.task_for(pet_id, directory.name).phase == "downloading" for directory in addon_dirs):
            return
        directories = tuple(self.pet_store._root_for(tier) / pet_id for tier in tiers)
        legacy_hd = self.hd_packs.hd_root / pet_id
        if legacy_hd not in directories and legacy_hd.is_dir():
            directories = (*directories, legacy_hd)
        def record_removed() -> None:
            for tier in tiers:
                self.pet_store.record_variant_removed(pet_id, tier)
            if legacy_hd in directories:
                self.hd_packs.record_pack_removed(pet_id)
            for directory in addon_dirs:
                self.addon_packs.record_pack_removed(pet_id, directory.name, emit_removed=False)

        self._remove_pack_selection(pet_id, (*directories, *addon_dirs), None, record_removed)

    def _remove_addon_pack(self, pet_id: str, addon_id: str) -> None:
        if self.storage_migration.is_busy or not is_valid_pet_id(pet_id) or not is_valid_addon_id(addon_id):
            return
        if not self.addon_packs.is_installed(pet_id, addon_id) or self.addon_packs.task_for(pet_id, addon_id).phase in {
            "downloading", "extracting",
        }:
            return
        directory = self.addon_packs.addon_root / pet_id / addon_id
        on_removed = partial(self.addon_packs.record_pack_removed, pet_id, addon_id, emit_removed=False)
        self._remove_pack_selection(pet_id, (directory,), None, on_removed, addon_only=True)

    def _on_store_pack_installed(self, pet_id: str, tier: str) -> None:
        if self._shut_down:
            return
        task = self.pet_store.task_for(pet_id)
        if not task.install_verified:
            self._reload_installed_pack(pet_id, tier, is_update=task.is_update)

    def _on_hd_pack_installed(self, pet_id: str) -> None:
        if self._shut_down:
            return
        task = self.hd_packs.task_for(pet_id)
        if not task.install_verified:
            self._reload_installed_pack(pet_id, "hd", is_update=task.is_update)

    def _verify_pack_install(
        self, controller: HdPackController | PetStoreController, pet_id: str,
        tier: str, transaction: PackInstallTransaction,
    ) -> None:
        is_update = controller.task_for(pet_id).is_update
        tier_change = (pet_id, tier) if tier in {"hd", "uhd"} and not is_update else None
        self._activate_pack_transaction(pet_id, transaction, tier_change=tier_change)

    def _verify_addon_install(self, pet_id: str, addon_id: str, transaction: PackInstallTransaction) -> None:
        self._activate_pack_transaction(pet_id, transaction, addon_id=addon_id)

    def _activate_pack_transaction(
        self, pet_id: str, transaction: PackInstallTransaction, *,
        tier_change: tuple[str, str] | None = None, addon_id: str | None = None,
    ) -> None:
        if self._shut_down:
            raise RuntimeError("应用正在退出，已中止安装。")
        previous = self._settings
        directory = transaction.directory.resolve()

        @contextmanager
        def receipt(plan: ReloadPlan) -> Iterator[None]:
            if isinstance(transaction, PackInstallTransaction):
                if isinstance(self.settings_store, SettingsStore):
                    with self.settings_store.committing_install(transaction.transaction_id, transaction.prepare_commit):
                        yield
                    transaction.commit(settings_transaction_id=transaction.transaction_id)
                else:
                    transaction.prepare_commit()
                    yield
                    transaction.commit()
            else:
                # Injected transaction implementations can inspect the staged selection.
                previous_catalogs = {target.pet: target.pet.catalog for target in plan.targets}
                try:
                    for target in plan.targets:
                        target.pet.catalog = target.prepared.catalog
                    transaction.commit()
                finally:
                    for pet, catalog in previous_catalogs.items():
                        pet.catalog = catalog
                yield

        try:
            for attempt in range(3):
                try:
                    refreshed = self._refresh_pets(
                        notify=False, tier_change=tier_change, validate_all=False, changed_pet=pet_id,
                        installed_pack=directory, before_save=receipt, installed_addon=addon_id,
                    )
                except ReloadPreparationStale:
                    # Retry with current settings and instances using the same
                    # pending directory and install receipt.
                    if attempt == 2 or self._shut_down:
                        raise
                    continue
                if not refreshed:
                    raise RuntimeError("无法启用正在更新的灵伴资源。")
                break
        except Exception:
            if isinstance(transaction, PackInstallTransaction) and transaction.committed:
                self.logger.exception("Could not refresh UI after committing the pack for %s", pet_id)
                return
            self.logger.exception("Could not activate newly installed pack for %s", pet_id)
            self._rollback_pack_install(transaction, directory)
            raise
        if self._settings != previous:
            self.tuning.settingsChanged.emit()
        self.ui.refresh(force=True)

    def _rollback_pack_install(self, transaction: PackInstallTransaction, directory: Path) -> None:
        """Keep the failed candidate blocked until its final reader exits."""
        guard = PackFileChange(directory)
        self._pack_changes.add(guard)
        barriers = self.render_resources.close_directory(guard, directory)
        barriers += self.render_resources.invalidate_directory(directory)
        if isinstance(transaction, PackInstallTransaction):
            transaction.defer_rollback(barriers)

        def finish() -> None:
            if self._shut_down:
                return  # The persisted transaction will be recovered on startup.
            if any(not barrier.is_set() for barrier in barriers):
                QTimer.singleShot(10, finish)
                return
            try:
                if isinstance(transaction, PackInstallTransaction):
                    store = self.settings_store
                    settings = store.read_install_state() if isinstance(store, SettingsStore) else None
                    if not transaction.rollback(settings=settings):
                        self.logger.warning("Preserving unresolved install for %s", directory)
                        transaction.require_recovery()
                        self._block_unresolved_install(directory)
                        return
                else:
                    transaction.rollback()
            except (OSError, ValueError):
                self.logger.exception("Could not restore the previous pack at %s", directory)
                self._block_unresolved_install(directory)
                return
            guard.finished.set()
            self._restore_pack_changes({change for change in self._pack_changes
                                        if change.directory == directory and change.finished.is_set()})

        finish()

    def _on_addon_pack_installed(self, pet_id: str, addon_id: str) -> None:
        if not self.addon_packs.install_was_verified(pet_id, addon_id):
            self._on_addon_pack_changed(pet_id, addon_id)

    def _on_addon_pack_changed(self, pet_id: str, addon_id: str) -> None:
        del addon_id
        if self._shut_down:
            return
        try:
            self._refresh_pets(notify=False, validate_all=False, changed_pet=pet_id)
        except (OSError, RuntimeError, ValueError) as error:
            self.logger.exception("Could not refresh pet %s after addon pack change", pet_id)
            message = f"无法重新载入 {pet_id} 扩展资源包：{error}"
            self.tray.show_message(PRODUCT_NAME, message)
            self.ui._status(message)
        finally:
            self.ui.refresh(force=True)

    def _on_music_pack_changed(self, pack_id: str) -> None:
        if self._shut_down:
            return
        directory = self.music_packs.pack_dir(pack_id).resolve()
        finished = {
            change
            for change in self._pack_changes
            if change.finished.is_set()
            and change.directory == directory
        }
        self._unblock_pack_changes(finished)
        self._reload_music_library()

    def _reload_music_library(self) -> None:
        root = self.music_packs.music_packs_root.absolute()

        def exclusions() -> frozenset[Path]:
            blocked = self._pack_recovery_pending | {change.directory for change in self._pack_changes}
            return frozenset(path for path in blocked if path.is_relative_to(root) or root.is_relative_to(path))

        excluded = exclusions()
        self._music_scan = load_available_music_library_async(
            self._music_executor, root, excluded_directories=excluded,
        )

        def publish(future: Future) -> None:
            if self._shut_down or future is not self._music_scan or root != self.music_packs.music_packs_root.absolute():
                return
            self._music_scan = None
            if excluded != exclusions():
                self._reload_music_library()
                return
            try:
                tracks = future.result()
            except Exception:
                self.logger.exception("Could not refresh music catalog")
                return
            self.music.set_builtin_tracks(tracks)
            self.music.resume_pack_media()
            self.ui.refresh(force=True)

        def ready(future: Future) -> None:
            if not self._shut_down and not future.cancelled():
                QTimer.singleShot(0, self._host_root, partial(publish, future))

        self._music_scan.add_done_callback(ready)

    def _reload_installed_pack(self, pet_id: str, tier: str, *, is_update: bool) -> None:
        if self._shut_down:
            return
        previous = self._settings
        try:
            # First UHD/HD installs activate the new tier. Updates reload the selected tier in place.
            tier_change = (pet_id, tier) if tier in {"hd", "uhd"} and not is_update else None
            self._refresh_pets(notify=False, tier_change=tier_change, validate_all=False, changed_pet=pet_id)
            if self._migrated_missing_pet_id == pet_id:
                self._migrated_missing_pet_id = None
        except (OSError, RuntimeError, ValueError) as error:
            self.logger.exception("Could not refresh newly installed %s pack for %s", tier, pet_id)
            message = f"无法载入 {pet_id} {tier} 资源包：{error}"
            self.tray.show_message(PRODUCT_NAME, message)
            self.ui._status(message)
            blocked_pets = [pet for pet in self.instance_router.by_pet_id(pet_id)
                            if self._pack_media_blocked(pet.catalog.manifest_path)]
            roots = (self.pet_store._root_for(tier), self.hd_packs.hd_root if tier == "hd" else None)
            directories = {root.resolve() / pet_id for root in roots if root is not None}
            finished = {change for change in self._pack_changes
                        if change.finished.is_set() and change.directory in directories}
            self._unblock_pack_changes(finished)
            for pet in blocked_pets:
                pet._pause_failed_playback(AtlasFrameError(tier, ValueError(message)))

        finally:
            if self._settings != previous:
                self.tuning.settingsChanged.emit()
            self.ui.refresh(force=True)

    def _run_auto_update_check(self) -> None:
        if self._shut_down:
            return
        if self._settings.auto_update_check_enabled:
            self.updater.check_for_updates(silent=True)
        self.hd_packs.refresh_catalog(silent=True)
        self.pet_store.refresh_catalog(silent=True)
        self.addon_packs.refresh_catalog(silent=True)
        self.music_packs.refresh_catalog(silent=True)

    def _on_update_available(self, release: object) -> None:
        if self._shut_down or not isinstance(release, ReleaseManifest):
            return
        try:
            self.tray.show_message(
                PRODUCT_NAME,
                f"发现新版本 v{release.version}，可在灵伴主控台「更新与反馈」查看并更新。",
            )
        except Exception:
            self.logger.exception("Could not show update-available tray notification")

    def _now_ms(self) -> int:
        return int(self._clock.elapsed())


def main(
    argv: list[str] | None = None,
    *,
    qapp: QApplication | None = None,
    guard_factory: Callable[[], SingleInstanceGuard] = SingleInstanceGuard,
    catalog_factory: Callable[[], AnimationCatalog] | None = None,
    settings_store_factory: Callable[[], SettingsStore] = _default_settings_store,
    startup_manager_factory: Callable[[], StartupManager] = _default_startup_manager,
    hook_factory: Callable[..., object] = LowLevelKeyboardHook,
    tray_factory: Callable[..., object] = TrayController,
    critical_error: Callable[[str, str], object] | None = None,
    stdout_writer: Callable[[str], object] = _write_stdout,
    run_event_loop: bool = True,
) -> int:
    return run_application(
        argv,
        controller_factory=DesktopPetApplication,
        self_test=run_self_test,
        argument_parser=parse_args,
        qapp=qapp,
        guard_factory=guard_factory,
        catalog_factory=catalog_factory,
        settings_store_factory=settings_store_factory,
        startup_manager_factory=startup_manager_factory,
        hook_factory=hook_factory,
        tray_factory=tray_factory,
        critical_error=critical_error,
        stdout_writer=stdout_writer,
        run_event_loop=run_event_loop,
    )

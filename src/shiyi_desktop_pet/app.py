"""Executable composition root for the standalone Shiyi desktop pet."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass, replace
from functools import partial
from itertools import islice
import logging
import os
from pathlib import Path
from random import Random
import subprocess
import sys
from threading import Event
from collections.abc import Callable, Collection, Iterator

from PySide6.QtCore import (
    QElapsedTimer,
    QPoint,
    QPointF,
    QStandardPaths,
    QTimer,
    Qt,
    QUrl,
)
from PySide6.QtGui import QCursor, QDesktopServices, QGuiApplication, QImage
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from ._animation_atlas import AtlasFrameError
from ._pet_pack_files import _MANIFEST_NAME, is_valid_pet_id
from .animation_catalog import AnimationCatalog
from .animation_player import AnimationTimeline
from .async_preloader import AsyncAtlasPreloader, PreloadCancelled, window_mask_image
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
from .audio_player import ActionAudioPlayer
from .autoplay import AutoplayBucketScheduler, AutoplayCandidate, AutoplayDefinition
from .behavior import BehaviorEngine, BehaviorMode
from .constants import KEY_TO_ACTION
from .feedback_service import FeedbackController
from .gaze import cursor_angle
from .geometry import Point, Rect, Size, clamp_position
from .hd_pack_service import HdPackController, PackFileAccess, PackFileChange, PackInstallTransaction
from .keyboard_hook import LowLevelKeyboardHook
from .menu_controller import MenuCommand, MenuController
from .modular_pack_service import AddonPackController, MusicPackController, cleanup_modular_pack_staging
from .multiform import MultiformController, RuntimeCommand
from .music_controller import MusicController
from .music_pack import UserMusicLibrary, load_available_music_library
from .models import (
    ActionId,
    ActionKey,
    ActionRole,
    PetActionDefinition,
    PetTransformationDefinition,
    RenderedFrame,
)
from .pet_presentation import (
    BodyAlphaCache,
    HoverSnapshot,
    PetPresentation,
    ScreenPlacement,
    center_position,
    rect_from_qrect,
    restore_window_position,
)
from .pet_registry import PetDefinition, PetLoadIssue, PetRegistry, PetRegistrySnapshot
from .pet_store_service import PetStoreController
from .storage_service import (
    StorageMigrationController,
    StorageResolution,
    StorageUsage,
    measure_storage_usage,
    resolve_pack_storage,
    validate_target_storage_dir,
)
from .wallpaper_service import (
    WallpaperDownloadController,
    apply_windows_desktop_wallpaper,
    wallpaper_for_pet,
)
from .pet_window import PetWindow
from .playback_coordinator import (
    PlaybackCoordinator,
    PlaybackOwner,
    _WANDER_PROFILES,
)
from .product import (
    APP_IDENTIFIER,
    DEFAULT_PET_ID,
    LOG_FILENAME,
    PRODUCT_NAME,
    PRODUCT_VERSION,
    SETTINGS_DIRECTORY,
)
from .resource_locator import resource_root
from .settings import (
    AppSettings,
    PetOverrides,
    SettingsStore,
    VALID_FORM_MUSIC_MODES,
    VALID_FORM_SWITCH_MODES,
    VALID_UI_THEMES,
    clamp_scale_percent,
)
from .single_instance import SingleInstanceGuard
from .speech_bubble import SpeechBubbleWindow
from .startup import StartupManager
from .tray_controller import TrayController
from .tuning_controller import AppSettingsController
from .tuning_catalog import form_weight_defaults, scripted_weight_override
from .ui.coordinator import CompanionUIManager
from .ui.previews import PetPreviewStore, _PendingPreview
from .ui.slim_tray_menu import SlimTrayMenu
from .update_service import ReleaseManifest, UpdateController, cleanup_update_artifacts
from .voice_controller import VoiceController
from .voice_player import VoicePlayer
from .wander import WanderPlanner
from .wander_motion import WanderMotion


_LOGGER = logging.getLogger(__name__)
_VOICE_TOGGLES = {"voice_enabled", "voice_subtitles_enabled", "voice_autoplay_enabled", "voice_on_click_enabled"}


@dataclass(frozen=True, slots=True)
class _PreparedPet:
    catalog: AnimationCatalog
    multiform: MultiformController
    autoplay: AutoplayBucketScheduler
    idle_action: ActionKey
    idle_frame: RenderedFrame
    icon: QImage


@dataclass(frozen=True, slots=True)
class PlaybackTransaction:
    token: int
    catalog: AnimationCatalog
    owner: PlaybackOwner
    action: ActionKey
    overlay: tuple[str, str] | None
    start: Callable[[], None]
    opening_identity: object | None
    target: tuple[int, int, bool, str]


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
        server_url: str | None = None,
        auto_check_updates: bool | None = None,
    ) -> None:
        self.qapp = qapp
        self.logger = logger or _LOGGER
        self.settings_store = settings_store
        self.startup_manager = startup_manager
        self._settings = (settings_store.load(defer_pet_validation=True)
                          if isinstance(settings_store, SettingsStore) else settings_store.load())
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
        requested_pet_id = initial_pet_id or self._settings.pet_id
        self._rng = random or Random()
        self._clock = QElapsedTimer()
        self._clock.start()
        self._pet_snapshot, selected_pet, prepared = self._prepare_startup_pet(
            requested_pet_id, catalog_factory
        )
        if isinstance(settings_store, SettingsStore):
            settings_store.pet_snapshot = self._pet_snapshot
        fallback_selected = selected_pet.pet_id != requested_pet_id
        self._deferred_pet_id = (
            self._settings.pet_id
            if fallback_selected and self._scan_missed_pet(self._pet_snapshot, requested_pet_id)
            else None
        )
        self._migrated_missing_pet_id: str | None = (
            requested_pet_id
            if fallback_selected and self._deferred_pet_id is None and requested_pet_id != DEFAULT_PET_ID
            else None
        )
        self._settings = replace(self._settings, pet_id=selected_pet.pet_id)
        self._open_pet_directory = open_pet_directory or (
            lambda path: QDesktopServices.openUrl(QUrl.fromLocalFile(str(path)))
        )
        self.catalog = prepared.catalog
        if self._pet_snapshot.previews.get(self.catalog.pet_id) is None:
            self._pet_snapshot.previews.capture(self.catalog.pet_id, prepared.icon)
        self._session_hover_digits_enabled = self._settings.hover_digits_enabled
        self._preview_scale_percent: int | None = None
        self._preview_scale_anchor: QPoint | None = None
        self._hook_available = True
        self._hook_notification_shown = False
        self._about_dialog = about_dialog
        self._playback = PlaybackCoordinator(
            BehaviorEngine(wander_enabled=self._settings.wander_enabled),
            AnimationTimeline(on_start=self._on_timeline_action_started),
        )
        self.behavior = self._playback.behavior
        self.timeline = self._playback.timeline
        self._motion = WanderMotion(WanderPlanner(self._rng))
        self.wander_planner = self._motion.planner
        self.gaze_smoother = self._playback.gaze_smoother
        if window_factory is PetWindow and sys.platform == "win32":
            self.window = PetWindow(
                self.catalog, use_window_mask=False, enable_dcomp=os.getenv("DESKTOP_COMPANION_DCOMP") == "1",
            )
        else:
            self.window = window_factory(self.catalog)
        try:
            self.window.media_blocked_supplier = lambda: self._pack_media_blocked(self.catalog.manifest_path)
            self.window.atlas_error_handler = self._pause_failed_playback
        except AttributeError:
            pass
        self._settings_save_timer = QTimer(self.window)
        self._settings_save_timer.setSingleShot(True)
        self._settings_save_timer.setInterval(300)
        self._settings_save_timer.timeout.connect(self._flush_settings)
        self._preloader = AsyncAtlasPreloader(
            parent=self.window, surface_cache=self.window._surface_cache,
            prepare_window_mask=self.window.uses_window_mask,
        )
        self._playback_token = 0
        self._pending_transaction: PlaybackTransaction | None = None
        self._opening_surface = None
        self._stream_request: tuple[object, int, int, bool] | None = None
        self._active_strip_action: tuple[ActionKey, tuple[str, str] | None] | None = None
        self._strip_coverage: tuple[object, ...] | None = None
        self._last_resident_form: str | None = None
        self._preloader.preloadFinished.connect(self._on_preload_finished, Qt.ConnectionType.QueuedConnection)
        self._preloader.frameReady.connect(self._on_stream_frame_ready, Qt.ConnectionType.QueuedConnection)
        self._preloader.frameFailed.connect(self._on_stream_frame_failed, Qt.ConnectionType.QueuedConnection)
        self._audio_player = audio_player or ActionAudioPlayer(
            self.window,
            enabled=self._settings.sound_enabled,
            logger=self.logger,
        )
        self._sounding_action: ActionKey | None = None
        self._audio_player.set_finished_callback(self._on_action_audio_finished)
        music_root = (
            self.settings_store.path.parent / "music"
            if isinstance(self.settings_store, SettingsStore)
            else roaming_data_dir / "music"
        )
        self.music = MusicController(
            UserMusicLibrary(music_root),
            self.window,
            builtin_tracks=load_available_music_library(music_packs_root),
            rng=self._rng,
            logger=self.logger,
        )
        self.music.configure(
            sound_enabled=self._settings.sound_enabled,
            form_music_mode=self._settings.form_music_mode,
        )
        self.music.set_form_track_continue_predicate(
            lambda: not self._settings.auto_form_switch_enabled
        )
        self.music.formTrackFinished.connect(self._on_form_track_finished)
        self.voice = VoiceController(
            self.window, player=voice_player,
            bubble_factory=lambda: SpeechBubbleWindow(self.window, mode=self._settings.ui_theme),
            start_speaking=lambda action, token: self._playback.start_speaking(self, action, token),
            stop_speaking=lambda token: self._playback.stop_speaking(self, token),
            on_busy_changed=self._on_voice_busy_changed,
            now_ms=lambda: self._now_ms(),
        )
        self.voice.configure(self._settings)
        self._voice_files = PackFileAccess(self.window)
        self._pack_changes: set[PackFileChange] = set()
        self._voice_files.releaseRequested.connect(self._release_pack_media)
        self._voice_files.changeFinished.connect(self._pack_change_finished, Qt.ConnectionType.QueuedConnection)
        if qa_window:
            window_flags = self.window.windowFlags()
            window_flags &= ~Qt.WindowType.WindowType_Mask
            self.window.setWindowFlags(window_flags | Qt.WindowType.Window)
            self.window.setWindowTitle(f"{APP_IDENTIFIER} QA")
        self.window.setWindowFlag(
            Qt.WindowType.WindowStaysOnTopHint, self._settings.always_on_top
        )
        self._presentation = PetPresentation(self.window)
        self._screens = ScreenPlacement(qapp, lambda point: QGuiApplication.screenAt(point))
        self._started = False
        self._shut_down = False
        self._shutdown_complete = False
        self._set_pet_playback(prepared)
        self.form_autoplay.reset(self._now_ms())
        self._playback.last_cursor_position = QCursor.pos()
        self._playback.last_cursor_move_ms = self._now_ms()
        self._playback.start(prepared.idle_action, self._now_ms())

        self.menu_controller = MenuController(
            lambda: self.settings,
            self.startup_manager.is_enabled,
            self.dispatch_menu,
            self.logger,
            pet_choices_supplier=lambda: self.pet_choices,
            action_items_supplier=self._action_menu_items,
            look_degrees_supplier=lambda: self.catalog.manual_look_degrees_for(self._current_form()),
            action_details_supplier=self._action_menu_details,
            gaze_frame_count_supplier=lambda: len(self.catalog.look_degrees_for(self._current_form())),
            shortcut_labels_supplier=lambda: self.catalog.digit_shortcut_labels(),
            transformation_items_supplier=lambda: self.catalog.transformations,
            effects_quality_available_supplier=lambda: self.catalog.has_optional_effects,
            sound_available_supplier=lambda: self.catalog.has_audio,
            voice_available_supplier=lambda: self.catalog.has_voice,
            base_size_supplier=lambda: self.catalog.base_body_size(self._current_form()),
        )
        self._body_menu = None
        self.tuning = AppSettingsController(self)
        self.tuning.petOverridesChanged.connect(self._on_pet_runtime_overrides_changed)
        if getattr(sys, "frozen", False) or (
            isinstance(settings_store, SettingsStore) and settings_store.path == roaming_data_dir / "settings.ini"
        ):
            cleanup_update_artifacts(
                local_data_dir / "updates", hd_packs_dir=hd_root, uhd_packs_dir=uhd_root, user_pets_dir=user_pets_root,
            )
            cleanup_modular_pack_staging(addon_root, music_packs_root)
        self.updater = update_controller or UpdateController(
            server_url=server_url,
            current_version=PRODUCT_VERSION,
            updates_dir=local_data_dir / "updates",
            logger=self.logger,
            parent=self.window,
        )
        self.feedback_client = feedback_controller or FeedbackController(
            server_url=server_url,
            app_version=PRODUCT_VERSION,
            log_path=local_data_dir / "logs" / LOG_FILENAME,
            logger=self.logger,
            parent=self.window,
        )
        self.hd_packs = hd_pack_controller or HdPackController(
            server_url=server_url,
            hd_root=hd_root,
            logger=self.logger,
            parent=self.window,
        )
        self.pet_store = pet_store_controller or PetStoreController(
            server_url=server_url,
            user_pets_root=user_pets_root,
            hd_root=hd_root,
            uhd_root=uhd_root,
            preview_cache_dir=local_data_dir / "cache" / "store-previews",
            logger=self.logger,
            parent=self.window,
        )
        self.pet_store.bind_hd_controller(self.hd_packs)
        self.addon_packs = addon_pack_controller or AddonPackController(
            server_url=server_url,
            addon_root=addon_root,
            logger=self.logger,
            parent=self.window,
        )
        self.music_packs = music_pack_controller or MusicPackController(
            server_url=server_url,
            music_packs_root=music_packs_root,
            logger=self.logger,
            parent=self.window,
        )
        self.wallpapers = WallpaperDownloadController(
            server_url=server_url,
            logger=self.logger,
            parent=self.window,
        )
        self.wallpapers.completed.connect(self._on_wallpaper_completed)
        self.storage_migration = StorageMigrationController(
            commit_callback=self._commit_storage_switch,
            file_access=self._voice_files,
            downloads_active=self._storage_downloads_active,
            logger=self.logger,
            parent=self.window,
        )
        self.storage_migration.migrationCompleted.connect(self._on_storage_migration_completed)
        self.hd_packs.file_access = self._voice_files
        self.pet_store.file_access = self._voice_files
        self.addon_packs.file_access = self._voice_files
        self.music_packs.file_access = self._voice_files
        for controller in (self.hd_packs, self.pet_store, self.addon_packs, self.music_packs, self.wallpapers):
            controller.storage_switch_in_progress = lambda: self.storage_migration.is_busy
        self.hd_packs.install_verifier = partial(self._verify_pack_install, self.hd_packs)
        self.pet_store.install_verifier = partial(self._verify_pack_install, self.pet_store)
        self._auto_check_updates = (
            QGuiApplication.platformName() != "offscreen"
            if auto_check_updates is None
            else bool(auto_check_updates)
        )
        self.updater.updateAvailable.connect(self._on_update_available)
        self.updater.deltaApplyStarted.connect(self.request_quit)
        self.hd_packs.packInstalled.connect(self._on_hd_pack_installed)
        self.pet_store.packInstalled.connect(self._on_store_pack_installed)
        self.addon_packs.packInstalled.connect(self._on_addon_pack_changed)
        self.addon_packs.packRemoved.connect(self._on_addon_pack_changed)
        self.music_packs.packInstalled.connect(self._on_music_pack_changed)
        self.music_packs.packRemoved.connect(self._on_music_pack_changed)
        self.ui = CompanionUIManager(self)
        self.tuning.saveFailed.connect(self.ui._status)
        if tray_factory is TrayController:
            self.tray = tray_factory(self.window, self.menu_controller, menu=SlimTrayMenu(self.ui, self.window))
        else:
            self.tray = tray_factory(self.window, self.menu_controller)
        self._pet_icon = prepared.icon
        self.tray.set_companion_icon(self._pet_icon, self.catalog.display_name)
        self.hook = hook_factory(
            self._hook_hit_test,
            enabled=self._session_hover_digits_enabled,
        )

        self.animation_timer = QTimer(self.window)
        self._animation_deadline: int | None = None
        self.animation_timer.setSingleShot(True)
        self.animation_timer.setInterval(16)
        self.animation_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.animation_timer.timeout.connect(self._animation_tick)
        self.gaze_timer = QTimer(self.window)
        self.gaze_timer.setInterval(50)
        self.gaze_timer.timeout.connect(self._gaze_tick)
        self.wander_timer = QTimer(self.window)
        self.wander_timer.setSingleShot(True)
        self.wander_timer.timeout.connect(self.begin_wander)
        self.autonomous_timer = QTimer(self.window)
        self.autonomous_timer.setSingleShot(True)
        self.autonomous_timer.timeout.connect(self._autonomous_timeout)
        self._audio_warmup = QTimer(self.window)
        self._audio_warmup.setSingleShot(True)
        self._audio_warmup.timeout.connect(self._preload_catalog_audio)
        self._pending_audio: Iterator[Path] = iter(())
        self._preview_warmup = QTimer(self.window)
        self._preview_warmup.setInterval(250)
        self._preview_warmup.timeout.connect(self._warm_next_preview)
        self._preview_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="pet-preview")
        self._preview_job: tuple[PetPreviewStore, _PendingPreview, Future[QImage | None]] | None = None
        self._update_check_timer = QTimer(self.window)
        self._update_check_timer.setSingleShot(True)
        self._update_check_timer.setInterval(4000)
        self._update_check_timer.timeout.connect(self._run_auto_update_check)

        self.window.action_requested.connect(
            lambda action: self.trigger_action(action, from_single_click=self.window.dispatching_single_click)
        )
        self.window.body_pressed.connect(self._on_body_pressed)
        self.window.menu_requested.connect(self.ui.open_popover)
        self.window.drag_started.connect(self.ui.close_popover)
        self.window.drag_started.connect(self._begin_drag)
        self.window.drag_moved.connect(self._drag_to)
        self.window.drag_finished.connect(self._finish_drag)
        self.hook.digit_pressed.connect(self._digit_pressed)
        self.hook.hook_failed.connect(self._hook_failed)
        self.qapp.screenAdded.connect(self._screen_added)
        self.qapp.screenRemoved.connect(self._screen_removed)
        for screen in self.qapp.screens():
            self._connect_screen(screen)

        self._show_frame(prepared.idle_frame)
        self._restore_position()
        self._refresh_hover_snapshot()
        if fallback_selected and self._deferred_pet_id is None:
            self._save_settings()
        self._publish_pets(self._pet_snapshot)

    @property
    def body_menu(self):
        if self._body_menu is None:
            self._body_menu = self.menu_controller.create_menu(self.window)
        return self._body_menu

    @property
    def settings(self) -> AppSettings:
        effective_hover = (
            self._settings.hover_digits_enabled
            and self._session_hover_digits_enabled
            and self._hook_available
        )
        if effective_hover == self._settings.hover_digits_enabled:
            return self._settings
        return replace(self._settings, hover_digits_enabled=effective_hover)

    @property
    def hover_snapshot(self) -> HoverSnapshot:
        return self._presentation.hover_snapshot

    @property
    def pet_choices(self) -> tuple[tuple[str, str], ...]:
        return self._pet_snapshot.choices

    @property
    def wander_target(self) -> Point | None:
        return self._motion.target

    @property
    def _wander_target(self) -> Point | None:
        return self._motion.target

    @_wander_target.setter
    def _wander_target(self, value: Point | None) -> None:
        self._motion.target = value

    @property
    def _wander_direction(self) -> int:
        return self._motion.direction

    @_wander_direction.setter
    def _wander_direction(self, value: int) -> None:
        self._motion.direction = value

    @property
    def _wander_area(self) -> Rect | None:
        return self._motion.area

    @_wander_area.setter
    def _wander_area(self, value: Rect | None) -> None:
        self._motion.area = value

    @property
    def _wander_action(self) -> ActionKey | None:
        return self._motion.action

    @_wander_action.setter
    def _wander_action(self, value: ActionKey | None) -> None:
        self._motion.action = value

    @property
    def _wander_phase(self) -> str | None:
        return self._motion.phase

    @_wander_phase.setter
    def _wander_phase(self, value: str | None) -> None:
        self._motion.phase = value

    @property
    def _wander_start(self) -> Point | None:
        return self._motion.start

    @_wander_start.setter
    def _wander_start(self, value: Point | None) -> None:
        self._motion.start = value

    @property
    def _manual_burst_start(self) -> Point | None:
        return self._motion.manual_burst_start

    @_manual_burst_start.setter
    def _manual_burst_start(self, value: Point | None) -> None:
        self._motion.manual_burst_start = value

    @property
    def _manual_burst_target(self) -> Point | None:
        return self._motion.manual_burst_target

    @_manual_burst_target.setter
    def _manual_burst_target(self, value: Point | None) -> None:
        self._motion.manual_burst_target = value

    @property
    def current_action(self) -> ActionKey:
        if self.behavior.current_action is not None:
            if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE:
                return self.timeline.action
            return self.behavior.current_action
        if self._motion.target is not None and self._motion.action is not None:
            return self._motion.action
        return self.catalog.idle_action_for(self._current_form())

    def _set_pet_playback(self, prepared: _PreparedPet) -> None:
        self._runtime_repeat_remaining = 0
        self._runtime_step_hold_ms = 0
        self._runtime_hold_until_ms: int | None = None
        self._default_idle_frame = prepared.idle_frame
        self._paused_idle_frame: RenderedFrame | None = None
        self.multiform = prepared.multiform
        self._voice_form = self.multiform.current_form
        self.form_autoplay = prepared.autoplay

    def _scan_pets(
        self,
        pet_id: str,
        *,
        validate_all: bool = False,
        hd_enabled: frozenset[str] | None = None,
        uhd_enabled: frozenset[str] | None = None,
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
            )
        elif hasattr(self.pet_registry, "publish_snapshot"):
            snapshot, validated = scan((pet_id, DEFAULT_PET_ID), publish=False)
        else:
            snapshot, validated = scan((pet_id, DEFAULT_PET_ID))
        selected = snapshot.by_id(pet_id) or snapshot.by_id(DEFAULT_PET_ID)
        if selected is None and snapshot.pets:
            selected = snapshot.pets[0]
        catalog = (
            validated
            if isinstance(validated, AnimationCatalog)
            and selected is not None
            and validated.pet_id == selected.pet_id
            else None
        )
        return snapshot, selected, catalog

    def _prepare_startup_pet(
        self,
        requested_pet_id: str,
        catalog_factory: Callable[[], AnimationCatalog] | None,
    ) -> tuple[PetRegistrySnapshot, PetDefinition, _PreparedPet]:
        snapshot, selected, scanned_catalog = self._scan_pets(requested_pet_id)
        if self._storage_resolution.fallback_reason:
            snapshot = replace(snapshot, scan_complete=False)
        candidates = (selected, snapshot.by_id(DEFAULT_PET_ID), *snapshot.pets)
        tried: set[str] = set()
        for candidate in candidates:
            if candidate is None or candidate.pet_id in tried:
                continue
            tried.add(candidate.pet_id)
            catalog = scanned_catalog if candidate is selected else None
            if candidate is selected and catalog_factory is not None:
                catalog = catalog_factory()
            overrides = self._settings.validated_overrides(snapshot)
            try:
                if catalog is None and isinstance(self.pet_registry, PetRegistry):
                    catalog = self.pet_registry.load_inspected_catalog(snapshot, candidate)
                prepared = self._prepare_pet(
                    candidate, catalog=catalog, overrides=overrides.get(candidate.pet_id, PetOverrides())
                )
            except (OSError, ValueError) as error:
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

    def _save_settings(
        self, settings: AppSettings | None = None, *, snapshot: PetRegistrySnapshot | None = None,
        preserve_deferred: bool = True,
    ) -> None:
        if settings is None:
            settings = self._settings
        if preserve_deferred and self._deferred_pet_id is not None:
            settings = replace(settings, pet_id=self._deferred_pet_id)
        store = self.settings_store
        scope = (store.using_pet_snapshot(snapshot)
                 if snapshot is not None and isinstance(store, SettingsStore) else nullcontext())
        with scope:
            store.save(settings)
        self._settings_save_timer.stop()
        self.tuning.settings_saved()

    def _schedule_save_settings(self) -> None:
        if not self._shut_down:
            self._settings_save_timer.start()

    def _flush_settings(self) -> None:
        self._settings_save_timer.stop()
        try:
            self._save_settings()
        except Exception as error:
            self.logger.warning("Could not save application settings: %s", error)
            if not self._shut_down:
                self.ui._status(f"设置尚未保存 · {error}")

    def _prepare_pet(
        self,
        definition: PetDefinition,
        *,
        catalog: AnimationCatalog | None = None,
        overrides: PetOverrides | None = None,
    ) -> _PreparedPet:
        if catalog is None:
            catalog = self._catalog_loader(definition)
        idle = catalog.idle_action_for(catalog.default_form)
        frame = catalog.rendered_frame(idle, 0, self._effects_quality())
        icon = catalog.icon_image()
        if frame.image.isNull() or icon.isNull():
            raise ValueError(f"{catalog.pet_id} 的首帧或预览无法解码。")
        multiform = MultiformController(
            default_form=catalog.default_form,
            forms=catalog.forms,
            transformations=catalog.transformations,
            sequences=catalog.sequences,
            speaking_actions=definition.speaking_action_ids,
            rng=self._rng,
            form_transition_effect=catalog.form_transition_effect,
            form_rotation_mode=catalog.form_rotation_mode,
            hold_form=not self._settings.auto_form_switch_enabled,
            now_ms=self._now_ms(),
        )
        self._apply_runtime_tuning(catalog, multiform, overrides=overrides)
        autoplay = self._build_autoplay(catalog, multiform, overrides=overrides)
        return _PreparedPet(catalog, multiform, autoplay, idle, frame, icon)

    def _apply_runtime_tuning(
        self, catalog: AnimationCatalog, multiform: MultiformController,
        *, overrides: PetOverrides | None = None,
    ) -> None:
        if overrides is None:
            overrides = self._settings.overrides_for(catalog.pet_id)
        form_weights = {}
        if len(catalog.forms) > 1 and overrides.form_weights:
            form_weights = form_weight_defaults(catalog.forms, catalog.default_form)
            form_weights.update(
                (form, weight) for form, weight in overrides.form_weights.items() if form in form_weights
            )
        multiform.set_tuning(form_weights, overrides.action_weights, self._now_ms())
        multiform.set_automatic_switch_mode(self._settings.form_switch_mode)

    def _build_autoplay(
        self, catalog: AnimationCatalog, multiform: MultiformController,
        *, overrides: PetOverrides | None = None,
    ) -> AutoplayBucketScheduler:
        if overrides is None:
            overrides = self._settings.overrides_for(catalog.pet_id)
        return AutoplayBucketScheduler(
            tuple(
                change for change in catalog.transformations
                if not multiform.peer_rotation and not (
                    multiform.uses_weighted_rotation
                    and change.autoplay is not None and change.autoplay.bucket == "form"
                )
            ),
            catalog.cooldown_groups,
            rng=self._rng,
            effective_weight=lambda definition, form: scripted_weight_override(
                definition, form, overrides.action_weights, multiform.automatic_form_allowed
            ),
        )

    def _autoplay_weight(self, definition: AutoplayDefinition) -> int | None:
        return scripted_weight_override(
            definition, self._current_form(), self.settings.overrides_for(self.catalog.pet_id).action_weights,
            self.multiform.automatic_form_allowed,
        )

    def _on_pet_runtime_overrides_changed(self, pet_id: str) -> None:
        if pet_id != self.catalog.pet_id or self._shut_down:
            return
        overrides = self._settings.overrides_for(pet_id)
        if self._sounding_action in overrides.muted_actions:
            self._stop_action_audio()
        self._apply_runtime_tuning(self.catalog, self.multiform, overrides=overrides)
        updated = self._build_autoplay(self.catalog, self.multiform, overrides=overrides)
        if updated.candidates != self.form_autoplay.candidates:
            updated.preserve_schedule(self.form_autoplay, self._now_ms())
            self.form_autoplay = updated
        if self.wander_target is None and not self.wander_timer.isActive():
            self._schedule_wander()
        elif self.wander_target is None and not self._motion.can_wander(self):
            self.wander_timer.stop()
        self._schedule_autonomous()

    def _current_form(self) -> str:
        return self.multiform.current_form

    def _release_pack_media(self, change: PackFileChange) -> None:
        self._pack_changes = {prior for prior in self._pack_changes if prior.blocks_playback}
        self._pack_changes.add(change)
        active_pet_dir = self.catalog.manifest_path.parent.resolve()
        addon_ctrl = getattr(self, "addon_packs", None)
        is_current_pet_addon = (
            addon_ctrl is not None
            and change.directory.parent.resolve() == (addon_ctrl.addon_root / self.catalog.pet_id).resolve()
        )
        music_ctrl = getattr(self, "music_packs", None)
        affects_active_pet = active_pet_dir == change.directory or is_current_pet_addon
        if self._preview_job is not None:
            _, pending, future = self._preview_job
            if any(path.is_relative_to(change.directory) for path in (pending.source.manifest, pending.source.atlas)):
                preview_drained = Event()
                future.add_done_callback(lambda _: preview_drained.set())
                change.release_barriers += (preview_drained,)
        is_music_pack = (music_ctrl is not None
                         and change.directory.parent.resolve() == music_ctrl.music_packs_root.resolve())
        release_music = getattr(getattr(self, "music", None), "release_pack_media", None)
        if (affects_active_pet or is_music_pack) and release_music is not None:
            release_music(change.directory)
        if affects_active_pet:
            self.animation_timer.stop()
            self._animation_deadline = None
            pending = self._pending_transaction
            self._pending_transaction = None
            self._playback_token += 1
            drained = self._preloader.detach()
            if drained is not None:
                change.release_barriers += (drained,)
            if pending is not None:
                self._playback.abort_pending_playback(self, pending.owner, settle=False)
            self.window._clear_surface_cache()
            self.catalog.clear_frame_cache()
            self._audio_warmup.stop()
            self._pending_audio = iter(())
            self._audio_player.clear_cache()
            self._on_action_audio_finished()
            self.voice.release_media()

    def _pack_change_finished(self, change: PackFileChange) -> None:
        if change.rolled_back and change in self._pack_changes:
            self._pack_changes.discard(change)
            self._motion.finish_manual_burst(self, snap=False)
            self._sync_animation_timer_pacing()

    def _pack_media_blocked(self, path: Path) -> bool:
        if not self._pack_changes:
            return False
        directory = path.parent.resolve()
        return any(change.blocks_playback and directory.is_relative_to(change.directory) for change in self._pack_changes)

    def _action_has_dedicated_audio(self, action: ActionKey | None) -> bool:
        if action is None or action not in self.catalog.action_ids or not self._settings.sound_enabled:
            return False
        definition = self.catalog.definition(action)
        if definition.audio_path is None:
            return False
        if self._settings.form_music_mode == "music_library":
            form_cfg = self.music.form_config
            key = str(action)
            if (
                form_cfg is not None
                and (key in form_cfg.trigger_actions or key.startswith("guzheng"))
                and (self.music.playing or bool(self.music.tracks))
            ):
                return False
        overrides = self._settings.overrides_for(self.catalog.pet_id)
        if action in overrides.muted_actions:
            return False
        return not self._pack_media_blocked(definition.audio_path)

    def _dedicated_audio_action_active(self) -> bool:
        if self._sounding_action is not None:
            return True
        return (
            self._pending_playback is not None
            and self._action_has_dedicated_audio(self._pending_action)
        )

    def _on_action_audio_finished(self) -> None:
        self._sounding_action = None
        self._sync_music_ducking()

    def _stop_action_audio(self) -> None:
        self._audio_player.stop()
        self._on_action_audio_finished()

    def _interrupt_voice(self) -> None:
        if self.voice.busy:
            self.voice.release_media()

    def _sync_music_ducking(self) -> None:
        self.music.set_ducked(self.voice.busy or self._sounding_action is not None)

    def _on_voice_busy_changed(self, busy: bool) -> None:
        self._sync_music_ducking()

    def _speak(
        self, *, clip_id: str | None = None, category: str | None = None,
        trigger: str | None = None, action: ActionKey | None = None, autoplay: bool = False,
        allow_speaking_action: bool = True,
    ) -> bool:
        pack = self.catalog.voice_pack
        if (
            pack is None or self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}
            or self._paused_idle_frame is not None
        ):
            return False
        if autoplay and self._dedicated_audio_action_active():
            return False
        if self._pack_media_blocked(pack.manifest_path):
            return False
        form = self._current_form()
        return self.voice.speak(
            pack, form_id=form, form_speaking_action=self.catalog.speaking_action_for(form),
            action_id=action if autoplay or trigger == "click" else (action or self.current_action), clip_id=clip_id,
            category=category, trigger=trigger, autoplay=autoplay,
            allow_speaking_action=allow_speaking_action,
        )

    def _download_wallpaper_command(self, command: MenuCommand) -> None:
        if self._shut_down:
            return
        pet_id = str(command.value or self.catalog.pet_id)
        asset = wallpaper_for_pet(pet_id)
        if asset is None or self.wallpapers.busy or self.storage_migration.is_busy:
            return
        if command.target:
            destination = Path(str(command.target))
        else:
            parent = self.ui.hub or self.ui.popover or self.window
            default_dir = (
                QStandardPaths.writableLocation(QStandardPaths.StandardLocation.PicturesLocation)
                or QStandardPaths.writableLocation(QStandardPaths.StandardLocation.DownloadLocation)
                or str(Path.home())
            )
            default_path = str(Path(default_dir) / asset.default_save_name)
            selected, _ = QFileDialog.getSaveFileName(
                parent,
                f"保存 {asset.title}（{asset.resolution} 无损原画）",
                default_path,
                "PNG 无损原画 (*.png)",
            )
            if not selected or self._shut_down:
                return
            destination = Path(selected)
            if destination.suffix.lower() != ".png":
                destination = destination.with_suffix(".png")
        self.wallpapers.start_download(pet_id, destination)

    def _on_wallpaper_completed(self, pet_id: str, saved_path: str) -> None:
        if self._shut_down or os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}:
            return
        asset = wallpaper_for_pet(pet_id)
        title = asset.title if asset else "4K 原画壁纸"
        resolution = asset.resolution if asset else "3840×2160"
        parent = self.ui.hub or self.window
        box = QMessageBox(parent)
        box.setIcon(QMessageBox.Icon.Information)
        box.setWindowTitle(f"{title} 下载完成")
        box.setText(f"{title}（{resolution} 无损原图）已保存至：\n{saved_path}")
        set_btn = (
            box.addButton("设为桌面壁纸", QMessageBox.ButtonRole.AcceptRole)
            if sys.platform == "win32"
            else None
        )
        open_btn = box.addButton("打开所在目录", QMessageBox.ButtonRole.ActionRole)
        box.addButton("完成", QMessageBox.ButtonRole.RejectRole)
        box.exec()
        if self._shut_down:
            return
        clicked = box.clickedButton()
        if set_btn is not None and clicked is set_btn:
            if apply_windows_desktop_wallpaper(Path(saved_path)):
                if self.ui.hub is not None:
                    self.ui.hub.set_status(f"已将「{title}」设为 Windows 桌面壁纸。")
            elif self.ui.hub is not None:
                self.ui.hub.set_status("未能自动设置壁纸，请在图片上右键选择「设置为桌面背景」。")
        elif clicked is open_btn:
            if sys.platform == "win32":
                subprocess.Popen(["explorer", "/select,", str(Path(saved_path).resolve())])
            else:
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(Path(saved_path).parent)))

    def _speak_command(self, command: MenuCommand) -> None:
        value = command.value
        if isinstance(value, dict):
            self._speak(clip_id=value.get("clip_id"), category=value.get("category"))
        elif command.target == "category":
            self._speak(category=value)
        else:
            self._speak(clip_id=value)

    def _dispatch_music_command(self, command: MenuCommand) -> None:
        kind = command.kind
        if kind == "music_next":
            self.music.next_track()
        elif kind == "music_toggle":
            self.music.toggle_paused()
        elif kind == "music_select" and command.value:
            self.music.play_track(str(command.value))
        elif kind == "music_remove" and command.value:
            self.music.remove_custom_track(str(command.value))
        elif kind == "music_import":
            paths: list[Path]
            if command.value:
                raw = command.value if isinstance(command.value, (list, tuple)) else [command.value]
                paths = [Path(p) for p in raw if p]
            else:
                parent = self.ui.hub or self.ui.popover or self.window
                selected, _ = QFileDialog.getOpenFileNames(
                    parent,
                    "导入本地音乐曲目",
                    "",
                    "音频文件 (*.mp3 *.wav *.ogg *.flac *.m4a);;所有文件 (*.*)",
                )
                paths = [Path(p) for p in selected if p]
            if paths:
                self.music.import_tracks(paths)

    def _sync_form_music(self) -> None:
        self.music.sync_context(
            self.catalog.pet_id, self._current_form(), self.catalog.music_pack
        )

    def _on_form_track_finished(self) -> None:
        """Exit a music-bound form cleanly once its full track finishes playing."""
        if (
            self._shut_down
            or self._paused_idle_frame is not None
            or not self._settings.auto_form_switch_enabled
            or self._settings.form_music_mode != "music_library"
            or self._playback.showcase_active
            or self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}
        ):
            return
        if self._current_form() == self.catalog.default_form:
            return
        if self.music.form_config is None:
            return
        now_ms = self._now_ms()
        command = self.multiform.request_restore(now_ms, manual=False)
        if command is not None:
            with self._recover_atlas_errors():
                self._execute_runtime_command(command)
                self.form_autoplay.reset(now_ms)
        self._schedule_autonomous()

    def _sync_voice_form(self, *, autoplay: bool = False, click_voice_token: int | None = None) -> None:
        self._sync_form_music()
        if not self.catalog.has_voice:
            return
        form = self._current_form()
        if self._voice_form != form:
            self._voice_form = form
            if click_voice_token is not None and self.voice.continue_in_form(click_voice_token, form):
                return
            self._interrupt_voice()
            if autoplay and self._started and not self.window.dispatching_single_click:
                self._speak(trigger="form_change", autoplay=True)

    def _autoplay_candidate(self, kind: str, key: str) -> AutoplayCandidate | None:
        return next(
            (
                candidate
                for candidate in self.form_autoplay.candidates
                if candidate.kind == kind and candidate.key == key and candidate.form == self._current_form()
            ),
            None,
        )

    def trigger_transformation(
        self, key: str, manual: bool = True, *, switch_mode: str | None = None
    ) -> bool:
        if self._paused_idle_frame is not None or (
            not manual and (not self._settings.auto_form_switch_enabled or self.voice.busy)
        ):
            return False
        if manual:
            self._interrupt_voice()
            self._cancel_showcase()
        if manual and switch_mode is None and self.multiform.direct_form_switches:
            switch_mode = self._settings.form_switch_mode
        current = self.multiform.current_transformation
        if not manual:
            change = next((change for change in self.catalog.transformations if change.key == key), None)
            if change is not None and self._autoplay_weight(change) == 0:
                return False
        if (
            manual and current is not None and current.key == key
            and current.ramp_duration_ms is not None
        ):
            self._restore_form()
            return True
        command = self.multiform.request_transformation(
            key,
            manual=manual,
            now_ms=self._now_ms(),
            hold_form=not self._settings.auto_form_switch_enabled,
            switch_mode=switch_mode,
        )
        if switch_mode is not None:
            return self._play_form_request(command, instant=switch_mode == "instant")
        if command is None:
            return False
        with self._recover_atlas_errors():
            self._execute_runtime_command(command)
            self._defer_autonomous()
            return True
        return False

    def trigger_sequence(
        self, key: str, manual: bool = True, *, switch_mode: str | None = None
    ) -> bool:
        if self._paused_idle_frame is not None or not manual:
            return False
        self._interrupt_voice()
        self._cancel_showcase()
        sequence = self.multiform.sequence(key)
        if manual and sequence.current_form_action in ("burstRight", "burstLeft"):
            # This menu item is an alias for the current form's manual burst, including interruption.
            action = sequence.steps_for(self._current_form())[0].action_id
            with self._recover_atlas_errors():
                self._trigger_action(self.catalog.resolve_action(action), manual=True, target_form=None)
                return True
            return False
        # A sequence can replace queued choreography at its already pending boundary.
        if manual and switch_mode is None and not self.multiform.has_queued_choreography:
            switch_mode = self._settings.form_switch_mode
        command = self.multiform.request_sequence(
            key, manual=manual, now_ms=self._now_ms(), switch_mode=switch_mode
        )
        if switch_mode is not None:
            return self._play_form_request(command, instant=switch_mode == "instant")
        if command is None:
            return False
        with self._recover_atlas_errors():
            self._execute_runtime_command(command)
            self._defer_autonomous()
            return True
        return False

    def _request_form(self, form: str, action: ActionKey | None = None) -> None:
        if self._paused_idle_frame is not None:
            return
        self._interrupt_voice()
        cancelled = self._cancel_showcase()
        instant = self._settings.form_switch_mode == "instant" or (
            action is not None
            and form == self._current_form()
            and not self.multiform.playing_sequence
            and not self.multiform.playing_form_switch
        )
        command = self.multiform.request_form(
            form,
            action=action,
            now_ms=self._now_ms(),
            hold_form=not self._settings.auto_form_switch_enabled,
            switch_mode="instant" if instant else "transition",
        )
        self._play_form_request(command, instant=instant)
        if cancelled and command is None:
            self._playback.resume_base(self)

    def _play_form_request(self, command: RuntimeCommand | None, *, instant: bool) -> bool:
        if command is None:
            self.ui.runtime_changed()
            return False
        self._playback.fixed_look_degrees = None
        self._playback.live_gaze_active = False
        self._playback.last_cursor_position = QCursor.pos()
        self._playback.last_cursor_move_ms = self._now_ms()
        self.gaze_smoother.reset()
        self.behavior.request_gaze(None)
        self._defer_autonomous()
        if instant:
            self._finish_scripted_playback()
            self._stop_action_audio()
            if command.form == self.catalog.default_form and command.action is None:
                self.form_autoplay.reset(self._now_ms())
        with self._recover_atlas_errors():
            if command.action is None:
                self._interrupt_wander(reschedule=False)
            self._execute_runtime_command(command)
            if command.action is not None:
                self._render_current_frame()
            return True
        return False

    def _manual_transformation_switch_mode(self) -> str | None:
        if self.multiform.direct_form_switches:
            return self._settings.form_switch_mode
        if self.multiform.playing_sequence and self._settings.form_switch_mode == "transition":
            return "transition"
        if self._current_form() == self.catalog.default_form:
            return None
        current = self.multiform.current_transformation
        if (
            not self._settings.auto_form_switch_enabled
            and self.multiform.playing_resident
            and current is not None
            and current.ramp_duration_ms is not None
        ):
            # An explicitly started, locked resident performance exits at a clip boundary.
            return None
        return self._settings.form_switch_mode

    def _execute_runtime_command(self, command: RuntimeCommand) -> None:
        self._playback.execute_runtime_command(self, command)

    def _finish_scripted_playback(self) -> None:
        self._runtime_repeat_remaining = 0
        self._runtime_step_hold_ms = 0
        self._runtime_hold_until_ms = None
        playback = getattr(self, "_playback", None)
        if playback is None:
            self.behavior.scripted_finished()
        else:
            playback.clear_runtime_motion(self)

    def _record_runtime_started(self, command: RuntimeCommand) -> None:
        if (
            command.started_kind is None
            or command.started_key is None
            or command.started_manual is None
        ):
            return
        candidate = self._autoplay_candidate(command.started_kind, command.started_key)
        if candidate is not None:
            self.form_autoplay.record_started(
                candidate,
                self._now_ms(),
                automatic=not command.started_manual,
            )

    def _show_cleanup_frame(self) -> None:
        presentation = getattr(self, "_presentation", None)
        if presentation is not None:
            presentation.displayed_frame = None
        frame = getattr(self, "_paused_idle_frame", None)
        if frame is None:
            frame = PetPresentation.cleanup_frame(self.catalog, self._current_form())
        self._show_frame(frame)

    def _hard_cancel_runtime(self, *, show_cleanup: bool = True) -> bool:
        if not self.multiform.engaged:
            return False
        timed_rotation = self.multiform.peer_rotation or self.multiform.uses_weighted_rotation
        self.multiform.hard_cancel(self._now_ms() if timed_rotation else 0)
        if hasattr(self, "voice"):
            self._sync_voice_form()
        self._finish_scripted_playback()
        if hasattr(self, "ui"):
            self.ui.runtime_changed()
        if show_cleanup:
            self._show_cleanup_frame()
        return True

    def start(self, *, startup: bool = False) -> None:
        if self._started or self._shut_down:
            return
        self._started = True
        self.tray.show()
        if self._storage_resolution.fallback_reason:
            self.tray.show_message(PRODUCT_NAME, self._storage_resolution.fallback_reason)
        if self._pet_snapshot.issues:
            self.tray.show_message(
                PRODUCT_NAME,
                f"已忽略 {len(self._pet_snapshot.issues)} 个无效宠物包。",
            )
        if startup:
            attribute = Qt.WidgetAttribute.WA_ShowWithoutActivating
            previous = self.window.testAttribute(attribute)
            self.window.setAttribute(attribute, True)
            try:
                self.window.show()
            finally:
                self.window.setAttribute(attribute, previous)
        else:
            self.window.show()
            self.window.raise_()
        self._refresh_hover_snapshot()
        opening = self.timeline.action
        if opening == self.catalog.idle_action_for(self._current_form()):
            self._warm_idle_opening(opening)
        self._show_action_frame(opening, 0, overlay=self.multiform.transition_overlay, synchronous=True)
        self._sync_form_music()
        self.window.flush_opening_pose()
        self.timeline.start(opening, self._now_ms())
        if self.catalog.has_audio and self._settings.sound_enabled:
            self._pending_audio = iter(dict.fromkeys(self._catalog_audio_paths(self.catalog)))
            self._audio_warmup.start(1500)
        if self._pet_snapshot.previews.has_pending:
            self._preview_warmup.start()
        self._sync_animation_timer_pacing()
        self._sync_gaze_timer()
        self._schedule_wander()
        self._schedule_autonomous()
        if self._auto_check_updates and self._settings.auto_update_check_enabled:
            self._update_check_timer.start()
        try:
            self.hook.start()
        except Exception as error:
            self.logger.exception("Keyboard hook startup failed")
            self._disable_hook_for_session(error)

    def _warm_idle_opening(self, idle: ActionKey) -> None:
        catalog = self.catalog
        quality = self._effects_quality()
        key = catalog.strip_surface_key(idle, 0, quality)
        if key is None:
            return
        _, _, atlas, row, col, _ = key
        scale = self._settings.scale_percent
        dpr = max(1.0, self.window.devicePixelRatioF())
        cap = self._cap_to_native()
        resident = catalog.prefers_resident_surfaces(
            idle, scale, dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap,
        )
        for identity, frame, surface in catalog.decode_strip_batch(
            idle, atlas, row, scale, dpr, quality, start_col=col, cap_to_native=cap, use_canonical_mirror=True,
        ):
            mask = window_mask_image(frame, surface, scale, dpr) if self.window.uses_window_mask else None
            self._preloader.surface_cache.put(
                identity, scale, dpr, surface, frame=frame, mask=mask, resident=resident,
                priority=catalog.resident_priority(idle), tag=(self._current_form(), quality, idle), cap_to_native=cap,
            )

    def _hide_for_shutdown(self, close_ui: Callable[[], None]) -> None:
        self.clear_scale_preview()
        self._shut_down = True
        self._cancel_showcase()
        self._settings_save_timer.stop()
        self.behavior.begin_shutdown()
        if self._pending_transaction is not None:
            self._cancel_playback_preload(resume_pacing=False)
        self.voice.release_media()
        self.music.release_media()
        try:
            self._save_window_position()
        except Exception:
            self.logger.exception("Could not capture window position")
        self.animation_timer.stop()
        self.gaze_timer.stop()
        self.wander_timer.stop()
        self.autonomous_timer.stop()
        self._audio_warmup.stop()
        self._pending_audio = iter(())
        self._preview_warmup.stop()
        self._update_check_timer.stop()
        self.window.hide()
        close_ui()
        try:
            self.tray.hide()
        except Exception:
            self.logger.exception("Could not hide tray icon")
        self._stop_action_audio()
        self._presentation.release_render_buffers()

    def shutdown(self) -> None:
        if self._shutdown_complete:
            return
        self._shutdown_complete = True
        if self._shut_down:
            self.ui.shutdown()
        else:
            self._hide_for_shutdown(self.ui.shutdown)
        self._flush_settings()
        self._hard_cancel_runtime(show_cleanup=False)
        self._preloader.shutdown()
        self._preview_worker.shutdown(wait=False, cancel_futures=True)
        self.updater.shutdown()
        self.feedback_client.shutdown()
        self.hd_packs.shutdown()
        self.pet_store.shutdown()
        self.wallpapers.shutdown()
        self.addon_packs.shutdown()
        self.music_packs.shutdown()
        self.storage_migration.stop()
        try:
            self.hook.stop()
        except Exception:
            self.logger.exception("Could not stop keyboard hook")
        self._audio_player.clear_cache()
        self.catalog.clear_frame_cache()

    def handle_ipc_command(self, command: str) -> None:
        if command == "activate":
            self.activate()
        elif command == "quit":
            self.request_quit()

    def activate(self) -> None:
        if self._shut_down:
            return
        self.window.show()
        self.window.raise_()
        self.window.activateWindow()
        self._refresh_hover_snapshot()
        self._speak(trigger="greeting", autoplay=True)

    def request_quit(self) -> None:
        if self._shut_down:
            return
        self._hide_for_shutdown(self.ui.close_popover)
        self.qapp.quit()

    def trigger_action(
        self, action: ActionKey, *, manual: bool = True, target_form: str | None = None,
        from_single_click: bool = False,
    ) -> None:
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                cancelled = manual and self._cancel_showcase()
                resolved = (
                    self._playback.choose_random_action(self, manual=manual)
                    if action is ActionId.RANDOM else self.catalog.resolve_action(action)
                )
                transition = None
                if resolved is not None:
                    transition = self._trigger_action(
                        resolved, manual=manual, target_form=target_form, interaction_voice=not from_single_click,
                    )
                elif cancelled:
                    self._playback.resume_base(self)
                if from_single_click and self.catalog.has_voice:
                    token = None
                    idle_action = self.catalog.idle_action_for(self._current_form())
                    allow_speaking = resolved is None or resolved == idle_action
                    if self._settings.voice_on_click_enabled and self._speak(
                        trigger="click", action=resolved, allow_speaking_action=allow_speaking,
                    ):
                        token = self.voice.utterance_id
                    if transition is not None and self._current_form() != transition.to_form:
                        self._playback.click_transition = (transition, token)

    def _trigger_action(
        self, resolved: ActionKey, *, manual: bool, target_form: str | None, interaction_voice: bool = True,
    ) -> PetTransformationDefinition | None:
        if not manual and self._effective_action_weight(resolved, 1) <= 0:
            return
        if target_form is not None and target_form not in self.catalog.forms_for_action(resolved):
            raise ValueError(f"action {resolved} does not belong to form {target_form}")
        if manual and self.catalog.has_form_bursts and target_form is None:
            requested = self.catalog.definition(resolved)
            if requested.role is ActionRole.BURST_MOVE:
                burst = self.catalog.bound_burst_for(self._current_form(), requested.direction)
                if burst is None:
                    return
                resolved = burst
        transformation = self.catalog.transformation_for_enter_action(resolved)
        if transformation is not None and target_form not in (None, transformation.from_form):
            transformation = None
        if not manual and self.voice.busy:
            return None
        if (
            manual
            and transformation is not None
            and transformation == self.multiform.current_transformation
        ):
            self._restore_form()
            return
        if transformation is not None:
            switch_mode = self._manual_transformation_switch_mode() if manual else None
            if (
                self.multiform.busy
                and self._current_form() == self.catalog.default_form
                and switch_mode != "transition"
            ):
                self._hard_cancel_runtime()
            if self.trigger_transformation(
                transformation.key, manual=manual, switch_mode=switch_mode
            ):
                return transformation
            return
        if manual:
            current_form = self._current_form()
            owner = target_form or self.catalog.form_for_action(resolved, current_form) or current_form
            replaces_local_clip = self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE and (
                current_form != self.catalog.default_form
                or not self.multiform.busy
                or self.multiform.playing_form_switch
                or (self.multiform.playing_sequence and self._settings.form_switch_mode == "transition")
            )
            if owner != current_form or replaces_local_clip:
                self._request_form(owner, resolved)
                return
        if self.multiform.busy:
            self._hard_cancel_runtime()
        self._playback.play_action(self, resolved, defer_autonomous=True, interaction_voice=interaction_voice)

    @property
    def _fixed_look_degrees(self) -> float | None:
        return self._playback.fixed_look_degrees

    @_fixed_look_degrees.setter
    def _fixed_look_degrees(self, value: float | None) -> None:
        self._playback.fixed_look_degrees = value

    @property
    def _live_gaze_active(self) -> bool:
        return self._playback.live_gaze_active

    @_live_gaze_active.setter
    def _live_gaze_active(self, value: bool) -> None:
        self._playback.live_gaze_active = value

    @property
    def _last_cursor_position(self) -> QPoint:
        return self._playback.last_cursor_position

    @_last_cursor_position.setter
    def _last_cursor_position(self, value: QPoint) -> None:
        self._playback.last_cursor_position = value

    @property
    def _last_cursor_move_ms(self) -> int:
        return self._playback.last_cursor_move_ms

    @_last_cursor_move_ms.setter
    def _last_cursor_move_ms(self, value: int) -> None:
        self._playback.last_cursor_move_ms = value

    @property
    def _last_random_group(self) -> str | None:
        return self._playback.last_random_group

    @_last_random_group.setter
    def _last_random_group(self, value: str | None) -> None:
        self._playback.last_random_group = value

    @property
    def _last_action_played_ms(self) -> dict[ActionKey, int]:
        return self._playback.last_action_played_ms

    @property
    def _showcase_active(self) -> bool:
        return self._playback.showcase_active

    @property
    def _autonomous_not_before_ms(self) -> int:
        return self._playback.autonomous_not_before_ms

    @_autonomous_not_before_ms.setter
    def _autonomous_not_before_ms(self, value: int) -> None:
        self._playback.autonomous_not_before_ms = value

    def _action_menu_items(self) -> tuple[tuple[str, ActionKey], ...]:
        items = self.catalog.action_menu_items(self._current_form())
        transformation = self.multiform.current_transformation
        if transformation is None:
            return items
        replacement = (
            f"正在结束{transformation.label}"
            if self.multiform.exit_requested
            else f"结束{transformation.label}"
        )
        return tuple(
            (replacement if action == transformation.enter_action else label, action)
            for label, action in items
        )

    def _action_menu_details(self) -> dict[ActionKey, str]:
        details = self.catalog.action_menu_details(self._current_form())
        transformation = self.multiform.current_transformation
        if transformation is not None and transformation.enter_action in details:
            label = transformation.label
            if self.multiform.exit_requested:
                description = (
                    f"“{label}”已收到结束请求。当前动作播放完毕后会接上退出动画，恢复默认形态。"
                )
            else:
                description = (
                    f"结束“{label}”。当前动作自然收尾后会播放退出动画，恢复默认形态。"
                )
            details[transformation.enter_action] = description
        return details

    def _restore_form(self) -> None:
        if self._paused_idle_frame is not None:
            return
        self._interrupt_voice()
        cancelled = self._cancel_showcase()
        command = self.multiform.request_restore(self._now_ms())
        if command is not None:
            with self._recover_atlas_errors():
                self._execute_runtime_command(command)
        elif cancelled:
            self._playback.resume_base(self)
        self._defer_autonomous()

    def _choose_wander_action(self, direction: int, distance: float) -> ActionKey | None:
        return self._motion.choose_action(
            self, direction, distance, self._playback.last_action_played_ms
        )

    def _choose_ratio_wander_plan(
        self, current: Point, target: Point, direction: int, area: Rect, *,
        max_distance: float | None = None,
    ) -> tuple[ActionKey, Point, int] | None:
        return self._motion.choose_ratio_plan(
            self, current, target, direction, area, self._playback.last_action_played_ms,
            max_distance=max_distance,
        )

    def start_showcase(self) -> None:
        if (not self._shut_down and self._paused_idle_frame is None
                and self.behavior.mode is not BehaviorMode.DRAGGING
                and not self._pack_media_blocked(self.catalog.manifest_path)):
            with self._recover_atlas_errors():
                self._playback.start_showcase(self)

    def _cancel_showcase(self) -> bool:
        return self._playback.cancel_showcase(self)

    def _on_body_pressed(self) -> None:
        with self._recover_atlas_errors():
            if self._cancel_showcase():
                self._playback.resume_base(self)

    def begin_wander(self) -> None:
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                self._playback.begin_wander(self)

    def dispatch_menu(self, command: MenuCommand) -> None:
        if self._shut_down:
            return
        self.window.cancel_pending_click()
        if command.kind == "quit":
            self.request_quit()
            return
        previous = self._settings
        try:
            if command.kind in {"pet", "refresh_pets"}:
                # A staged candidate can fail while the active pet remains healthy.
                self._dispatch_menu(command)
            else:
                with self._recover_atlas_errors():
                    self._dispatch_menu(command)
        finally:
            if self._settings is not previous:
                self.tuning.settingsChanged.emit()

    def _dispatch_menu(self, command: MenuCommand) -> None:
        if command.kind == "download_wallpaper":
            self._download_wallpaper_command(command)
            return
        if command.kind == "speak":
            self._speak_command(command)
            return
        if command.kind in {"music_next", "music_toggle", "music_select", "music_import", "music_remove"}:
            self._dispatch_music_command(command)
            self.ui.refresh(force=True)
            return
        if command.kind == "voice_volume" or (command.kind == "toggle" and command.target in _VOICE_TOGGLES):
            if command.kind == "voice_volume":
                volume = float(command.value)
                if not 0.0 <= volume <= 1.0:
                    raise ValueError("voice_volume must be between 0 and 1")
                updated = replace(self._settings, voice_volume=volume)
                self._schedule_save_settings()
            else:
                updated = replace(self._settings, **{command.target: bool(command.value)})
                self._save_settings(updated)
            self._settings = updated
            self.voice.configure(updated)
            self.ui.refresh()
            return
        if command.kind in {
            "pet", "refresh_pets", "about", "ui_theme", "form", "form_switch_mode", "form_music_mode",
            "open_pets_directory", "open_storage_directory", "change_storage_directory",
            "reset_storage_directory", "hd_pack_mode", "pack_tier_mode", "hd_pack_remove",
            "store_remove_variant", "store_remove_pet", "store_dismiss_migration",
            "addon_pack_remove", "music_pack_remove",
        } or (
            command.kind == "toggle"
            and command.target in {"menu_details_enabled", "startup_enabled", "auto_update_check_enabled"}
        ):
            try:
                self._dispatch_menu_command(command)
            finally:
                self.ui.refresh(force=command.target == "startup_enabled" or command.kind.startswith("store_"))
            return
        if command.kind in {"action", "preview_action", "sequence", "transformation", "restore_form",
                            "look", "free_look", "center"} and not self._showcase_active:
            self._interrupt_wander(reschedule=False)
        try:
            self._dispatch_menu_command(command)
        finally:
            self._schedule_wander()
            self._schedule_autonomous()
            self.ui.refresh()

    def _dispatch_menu_command(self, command: MenuCommand) -> None:
        kind = command.kind
        if kind == "preview_action":
            if self._paused_idle_frame is None:
                action = self.catalog.resolve_action(command.value)
                self._interrupt_voice()
                self._cancel_showcase()
                if self.multiform.busy:
                    self._hard_cancel_runtime()
                self._playback.play_action(self, action, defer_autonomous=True, preview=True)
            return
        if kind == "action":
            if command.target is None:
                self.trigger_action(command.value)
            else:
                self.trigger_action(command.value, target_form=command.target)
            return
        if kind == "form":
            self._request_form(str(command.value))
            return
        if kind == "transformation":
            mode = self._manual_transformation_switch_mode()
            if mode is None:
                self.trigger_transformation(str(command.value), manual=True)
            else:
                self.trigger_transformation(str(command.value), manual=True, switch_mode=mode)
            return
        if kind == "sequence":
            if self.multiform.engaged:
                self.trigger_sequence(
                    str(command.value), manual=True, switch_mode=self._settings.form_switch_mode
                )
            else:
                self.trigger_sequence(str(command.value), manual=True)
            return
        if kind == "restore_form":
            self._restore_form()
            return
        if kind == "look":
            if self._paused_idle_frame is None and (
                self.catalog.supports_gaze or self.catalog.supports_gaze_for(self._current_form())
            ):
                self._interrupt_voice()
                self._playback.request_fixed_look(self, float(command.value))
            return
        if kind == "showcase":
            self.start_showcase()
            return
        if kind == "free_look":
            self._playback.fixed_look_degrees = None
            self._playback.live_gaze_active = False
            self.gaze_smoother.reset()
            self.behavior.request_gaze(None)
            self._render_current_frame()
            return
        if kind == "ui_theme":
            if command.value not in VALID_UI_THEMES:
                raise ValueError(f"unsupported UI theme: {command.value}")
            updated = replace(self._settings, ui_theme=command.value)
            self._save_settings(updated)
            self._settings = updated
            self.voice.configure(updated)
            return
        if kind == "form_switch_mode":
            if command.value not in VALID_FORM_SWITCH_MODES:
                raise ValueError(f"unsupported form switch mode: {command.value}")
            updated = replace(self._settings, form_switch_mode=command.value)
            self._save_settings(updated)
            self._settings = updated
            return
        if kind == "form_music_mode":
            mode = str(command.value or "").strip().lower()
            if mode not in VALID_FORM_MUSIC_MODES:
                raise ValueError(f"unsupported form music mode: {command.value}")
            updated = replace(self._settings, form_music_mode=mode)
            self._save_settings(updated)
            self._settings = updated
            self.music.configure(
                sound_enabled=updated.sound_enabled,
                form_music_mode=mode,
            )
            if mode == "music_library" and self.music.playing and self._sounding_action is not None:
                self._stop_action_audio()
            self._schedule_autonomous()
            return
        if kind == "toggle":
            self._dispatch_toggle(command.target, bool(command.value))
            return
        if kind == "scale":
            self._preview_scale_percent = None
            anchor, self._preview_scale_anchor = self._preview_scale_anchor, None
            clamped = clamp_scale_percent(int(command.value))
            self._settings = replace(self._settings, scale_percent=clamped)
            dpr = max(1.0, float(self.window.devicePixelRatioF()))
            self._preloader.retarget(clamped, dpr, cap_to_native=self._cap_to_native())
            self._rescale_current_frame(async_rehydrate=self._started)
            if anchor is not None:
                self.window.move_anchor(anchor)
                self._refresh_hover_snapshot()
            self._recover_window_visibility()
            self._save_window_position()
            self._schedule_save_settings()
            return
        if kind == "pet":
            self._switch_pet(str(command.value))
            return
        if kind == "refresh_pets":
            self._refresh_pets(notify=True)
            return
        if kind == "open_pets_directory":
            self._open_user_pet_directory()
            return
        if kind == "open_storage_directory":
            self._open_storage_directory()
            return
        if kind == "change_storage_directory":
            self._prompt_change_storage_directory(command.value)
            return
        if kind == "reset_storage_directory":
            self._prompt_reset_storage_directory()
            return
        if kind in {"hd_pack_mode", "pack_tier_mode"}:
            self._set_hd_pack_mode(str(command.target or ""), command.value)
            return
        if kind == "hd_pack_remove":
            self._remove_hd_pack(str(command.target or ""))
            return
        if kind == "store_remove_variant":
            self._remove_store_variant(str(command.target or ""), str(command.value))
            return
        if kind == "store_remove_pet":
            self._remove_store_pet(str(command.target or ""))
            return
        if kind == "store_dismiss_migration":
            self._migrated_missing_pet_id = None
            return
        if kind == "addon_pack_remove":
            self.addon_packs.remove_pack(str(command.target or ""), str(command.value or ""))
            return
        if kind == "music_pack_remove":
            self.music_packs.remove_pack(str(command.target or command.value or ""))
            return
        if kind == "animation_speed":
            self._settings = replace(self._settings, animation_speed=str(command.value))
            self._schedule_save_settings()
            return
        if kind == "effects_quality":
            value = str(command.value)
            if value not in {"full", "simplified"}:
                raise ValueError(f"unsupported effects quality: {value}")
            if value == self._settings.effects_quality:
                return
            self._settings = replace(self._settings, effects_quality=value)
            self._preloader.demote_resident_except(
                tag_predicate=lambda tag: isinstance(tag, tuple) and len(tag) >= 2 and tag[1] == value
            )
            self._alpha_cache.clear()
            self._presentation.displayed_frame = None
            self._render_current_frame()
            self._save_settings()
            return
        if kind == "movement_speed":
            self._settings = replace(self._settings, movement_speed=str(command.value))
            self._schedule_save_settings()
            return
        if kind == "wander_intensity":
            value = str(command.value)
            if value not in _WANDER_PROFILES:
                raise ValueError(f"unsupported wander intensity: {value}")
            self._settings = replace(self._settings, wander_intensity=value)
            self._schedule_save_settings()
            return
        if kind == "gaze_mode":
            value = str(command.value)
            if value not in {"active", "always"}:
                raise ValueError(f"unsupported gaze mode: {value}")
            self._settings = replace(self._settings, gaze_mode=value)
            self._schedule_save_settings()
            self._playback.last_cursor_position = QCursor.pos()
            self._playback.last_cursor_move_ms = self._now_ms()
            self._playback.live_gaze_active = False
            self.gaze_smoother.reset()
            return
        if kind == "center":
            self.center_on_cursor_screen()
            return
        if kind == "about":
            if self._about_dialog is QMessageBox.about:
                self.ui.open_hub("about")
                return
            names = "、".join(display_name for _, display_name in self.pet_choices)
            self._about_dialog(
                self.window,
                f"关于{PRODUCT_NAME}",
                f"{PRODUCT_NAME} {PRODUCT_VERSION}\n"
                f"可用宠物：{len(self.pet_choices)}（{names}）",
            )
            return
        raise ValueError(f"unsupported menu command: {kind}")

    def _switch_pet(self, pet_id: str, *, force: bool = False) -> None:
        definition = self._pet_snapshot.by_id(pet_id)
        if definition is None:
            raise ValueError(f"unknown pet: {pet_id}")
        if (
            not force
            and self._paused_idle_frame is None
            and self._deferred_pet_id is None
            and pet_id == self._settings.pet_id
            and self.catalog.pet_id == pet_id
        ):
            if self._migrated_missing_pet_id is not None:
                self._migrated_missing_pet_id = None
                self.ui.refresh(force=True)
            return
        catalog = (
            self.pet_registry.load_inspected_catalog(self._pet_snapshot, definition)
            if isinstance(self.pet_registry, PetRegistry)
            else None
        )
        prepared = self._prepare_pet(definition, catalog=catalog)
        self._commit_pet(prepared, replace(self._settings, pet_id=pet_id))
        self._migrated_missing_pet_id = None
        self._pet_snapshot.previews.capture(pet_id, prepared.icon)
        self.ui.reanchor_popover()

    def _commit_pet(
        self, prepared: _PreparedPet, settings: AppSettings, *, snapshot: PetRegistrySnapshot | None = None,
        completed_changes: Collection[PackFileChange] = (),
    ) -> None:
        self.clear_scale_preview()
        rng_state = self._rng.getstate()
        try:
            prepared.autoplay.reset(self._now_ms())
            presentation = self._stage_pet_window(prepared, settings, snapshot=snapshot)
        except BaseException:
            self._rng.setstate(rng_state)
            self._motion.finish_manual_burst(self, snap=False)
            raise

        self.animation_timer.stop()
        self.voice.release_media(reset_context=True)
        pack_music_dir = (
            self.catalog.music_pack.manifest_path.parent
            if self.catalog.music_pack is not None
            else None
        )
        self.music.release_pack_media(pack_music_dir)
        self._cancel_showcase()
        self._cancel_playback_preload(resume_pacing=False)
        self._hard_cancel_runtime(show_cleanup=False)
        self.wander_timer.stop()
        self.autonomous_timer.stop()
        self._motion.reset()
        self._motion.finish_manual_burst(self, snap=False)
        was_paused = self._paused_idle_frame is not None
        if self.catalog is not prepared.catalog:
            self.catalog.clear_frame_cache()
        self.catalog = prepared.catalog
        self._set_pet_playback(prepared)
        self._presentation = presentation
        self._pet_icon = prepared.icon
        self._settings = settings
        self._deferred_pet_id = None
        self._playback.fixed_look_degrees = None
        self._playback.live_gaze_active = False
        self.gaze_smoother.reset()
        self.behavior.request_gaze(None)
        if self.behavior.current_action is not None:
            self.behavior.manual_finished()
        self._playback.last_random_action = None
        self._playback.last_random_group = None
        self._playback.last_action_played_ms.clear()
        self._audio_warmup.stop()
        self._pending_audio = iter(())
        self._audio_player.clear_cache()
        self._on_action_audio_finished()
        if self._started and self._settings.sound_enabled:
            self._pending_audio = iter(dict.fromkeys(self._catalog_audio_paths(prepared.catalog)))
            self._audio_warmup.start(1500)
        self._pack_changes.difference_update(completed_changes)
        self._playback.start(prepared.idle_action, self._now_ms())
        self._sync_form_music()
        self._sync_animation_timer_pacing()
        if was_paused:
            self._sync_gaze_timer()
        self._schedule_wander()
        self._schedule_autonomous()

    def _stage_pet_window(
        self, prepared: _PreparedPet, settings: AppSettings, *, snapshot: PetRegistrySnapshot | None = None
    ) -> PetPresentation:
        # Keep the old timeline, audio and published hover snapshot live until
        # reversible window updates and the atomic settings write have succeeded.
        old_frame = self.window.current_frame
        old_position = self.window.pos()
        old_scale = self.window.scale_percent
        old_catalog = self.catalog
        undo: list[Callable[[], object]] = []
        presentation = PetPresentation(self.window)

        def restore_frame() -> None:
            try:
                if old_frame is not None:
                    self.window.set_frame(old_frame, old_scale, preserve_anchor=False)
            finally:
                self.window.move(old_position)

        def restore_window() -> None:
            self.window.set_catalog(old_catalog)
            restore_frame()

        try:
            undo.append(lambda: self.window.set_catalog(old_catalog))
            self.window.set_catalog(prepared.catalog)
            undo[-1] = restore_window
            presentation.show_frame(prepared.idle_frame, settings.scale_percent)
            try:
                area = self._current_screen_area()
            except RuntimeError:
                pass
            else:
                position = clamp_position(self._pet_position(), self._pet_size(), area)
                self.window.move_pet(QPointF(position.x, position.y))
            undo.append(
                lambda: self.tray.set_companion_icon(self._pet_icon, old_catalog.display_name)
            )
            self.tray.set_companion_icon(prepared.icon, prepared.catalog.display_name)
            presentation.refresh_hover_snapshot(QCursor.pos())
            self._save_settings(settings, snapshot=snapshot, preserve_deferred=False)
        except BaseException:
            for restore in reversed(undo):
                try:
                    restore()
                except Exception:
                    self.logger.exception("Could not restore the previous pet window")
            raise
        return presentation

    @PackFileAccess.reading()
    def _refresh_pets(
        self, *, notify: bool, tier_change: tuple[str, bool | str] | None = None, validate_all: bool = True,
        changed_pet: str | None = None, installed_pack: Path | None = None, force_settings_save: bool = False,
    ) -> bool:
        # Only a catalog scanned after the swap may reopen media at the same paths.
        completed_changes = {change for change in self._pack_changes if change.finished.is_set()}
        requested_pet_id = self._deferred_pet_id or self._settings.pet_id
        settings = self._settings
        target_tier: str | None = None
        if tier_change is not None:
            pet_id, raw_tier = tier_change
            target_tier = self._normalize_pack_tier(raw_tier)
            hd_enabled = settings.hd_pack_pets
            uhd_enabled = settings.uhd_pack_pets
            if target_tier == "uhd":
                settings = replace(
                    settings,
                    hd_pack_pets=hd_enabled - {pet_id},
                    uhd_pack_pets=uhd_enabled | {pet_id},
                )
            elif target_tier == "hd":
                settings = replace(
                    settings,
                    hd_pack_pets=hd_enabled | {pet_id},
                    uhd_pack_pets=uhd_enabled - {pet_id},
                )
            else:
                settings = replace(
                    settings,
                    hd_pack_pets=hd_enabled - {pet_id},
                    uhd_pack_pets=uhd_enabled - {pet_id},
                )
        snapshot, selected, scanned_catalog = self._scan_pets(
            requested_pet_id,
            validate_all=validate_all,
            hd_enabled=settings.hd_pack_pets,
            uhd_enabled=settings.uhd_pack_pets,
        )
        if self._scan_missed_pet(snapshot, requested_pet_id):
            if changed_pet == requested_pet_id or installed_pack is not None:
                raise ValueError("无法重新载入当前灵伴资源。")
            if notify:
                message = (
                    "当前宠物资源暂时无法读取，继续使用当前宠物。"
                    if snapshot.scan_complete
                    else "无法扫描全部宠物目录，继续使用当前宠物。"
                )
                self.tray.show_message(PRODUCT_NAME, message)
            return False
        if selected is None:
            if installed_pack is not None:
                raise ValueError("无法重新载入新安装的灵伴资源。")
            if notify:
                self.tray.show_message(PRODUCT_NAME, "没有发现可用宠物，继续使用当前宠物。")
            return False
        if tier_change is not None:
            target = snapshot.by_id(pet_id)
            if target is None or target.pack_tier != target_tier:
                raise ValueError("无法载入所选资源版本。")
        settings = replace(settings, pet_id=selected.pet_id, pet_overrides=settings.validated_overrides(snapshot))
        affected = changed_pet or (tier_change[0] if tier_change else None)
        if installed_pack is not None and selected.manifest_path.parent.resolve() != installed_pack:
            # An installed tier can be valid while a different tier or pet remains active.
            target = snapshot.by_id(changed_pet) if changed_pet is not None else None
            if target is None or target.manifest_path.parent.resolve() != installed_pack:
                target = PetRegistry._load_definition(installed_pack, is_bundled=False)
            if target.pet_id != changed_pet:
                raise ValueError("新安装的资源包与所选灵伴不匹配。")
            self._prepare_pet(target, overrides=settings.overrides_for(target.pet_id))
        if affected is None or affected == self._settings.pet_id or selected.pet_id != self._settings.pet_id:
            prepared = self._prepare_pet(
                selected, catalog=scanned_catalog, overrides=settings.overrides_for(selected.pet_id)
            )
            self._commit_pet(prepared, settings, snapshot=snapshot, completed_changes=completed_changes)
            if snapshot.previews.get(selected.pet_id) is None:
                snapshot.previews.capture(selected.pet_id, prepared.icon)
        else:
            if self._settings != settings or installed_pack is not None or force_settings_save:
                self._save_settings(settings, snapshot=snapshot)
                self._settings = settings
            self._pack_changes.difference_update(
                c for c in completed_changes if c.directory.name == affected or c.directory.parent.name == affected
            )
        self._publish_pets(snapshot)
        self._pet_snapshot = snapshot
        if self._started and snapshot.previews.has_pending:
            self._preview_warmup.start()
        if self._migrated_missing_pet_id is not None and snapshot.by_id(self._migrated_missing_pet_id):
            self._migrated_missing_pet_id = None
        if isinstance(self.settings_store, SettingsStore):
            self.settings_store.pet_snapshot = snapshot
        self.ui.reanchor_popover()
        if notify:
            message = f"已发现 {len(snapshot.pets)} 只可用宠物。"
            if snapshot.issues:
                message += f" 已忽略 {len(snapshot.issues)} 个无效宠物包。"
            self.tray.show_message(PRODUCT_NAME, message)
        return True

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

    def storage_usage(self) -> StorageUsage:
        return measure_storage_usage(self.active_storage_root())

    def _open_storage_directory(self) -> None:
        root = self.active_storage_root()
        root.mkdir(parents=True, exist_ok=True)
        if self._open_pet_directory(root) is False:
            self.tray.show_message(PRODUCT_NAME, "无法打开资源存储目录。")

    def _prompt_change_storage_directory(self, explicit_target: object = None) -> None:
        parent = self.ui.hub or self.window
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
            return
        usage = self.storage_usage()
        migrate_existing = False
        if usage.pack_count > 0:
            answer = QMessageBox.question(
                parent,
                "迁移已有灵宠资源包",
                f"当前目录共有 {usage.pack_count} 个已下载的灵宠资源包。\n\n"
                "是否自动将已有资源包迁移到新目录？\n"
                "· 选择「是」：后台复制到新目录并清理旧目录（失败自动回滚）\n"
                "· 选择「否」：仅切换存储路径，保留旧目录中的文件",
                QMessageBox.StandardButton.Yes
                | QMessageBox.StandardButton.No
                | QMessageBox.StandardButton.Cancel,
                QMessageBox.StandardButton.Yes,
            )
            if answer == QMessageBox.StandardButton.Cancel:
                return
            migrate_existing = answer == QMessageBox.StandardButton.Yes
        self.switch_pack_storage(Path(selected), migrate_existing=migrate_existing)

    def _prompt_reset_storage_directory(self) -> None:
        if not self.is_custom_storage:
            return
        parent = self.ui.hub or self.window
        self._check_storage_switch_available()
        if self.active_storage_root().resolve() == self._default_storage_root.resolve():
            self.switch_pack_storage(None, migrate_existing=False)
            return
        usage = self.storage_usage()
        migrate_existing = False
        if usage.pack_count > 0:
            answer = QMessageBox.question(
                parent,
                "恢复默认存储路径",
                f"是否将当前自定义目录中的 {usage.pack_count} 个灵宠资源包自动迁回默认目录？\n"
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
                or self.music_packs.is_busy or self.wallpapers.busy)

    def _check_storage_switch_available(self) -> None:
        if self.storage_migration.is_busy:
            raise ValueError("正在迁移灵宠资源包，请稍候完成。")
        if self._storage_downloads_active():
            raise ValueError("当前有资源正在下载中，请等待下载完成或取消后再更改存储路径。")

    def switch_pack_storage(self, target_root: Path | None, *, migrate_existing: bool) -> bool:
        self._check_storage_switch_available()

        current_root = self.active_storage_root().resolve()
        dest = self._default_storage_root.resolve() if target_root is None else Path(target_root)

        if target_root is None and current_root == dest:
            updated = replace(self._settings, pack_storage_dir="")
            self._save_settings(updated)
            self._settings = updated
            self._storage_resolution = StorageResolution(
                configured_dir="",
                active_root=dest,
                default_root=dest,
                is_custom=False,
            )
            self._refresh_pets(notify=False, validate_all=True)
            self.ui.refresh(force=True)
            self.ui._status("已恢复默认资源存储路径。")
            return True

        required = self.storage_usage().total_bytes if migrate_existing else 0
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

    def _commit_storage_switch(
        self,
        source: Path,
        target: Path,
        migrate_existing: bool,
        packs: list[tuple[str, str, Path]],
        staging: Path | None,
    ) -> None:
        del source, migrate_existing, staging
        old_pack_dirs = [pack_dir for _, _, pack_dir in packs]
        if self.catalog.manifest_path.parent.resolve() not in {p.resolve() for p in old_pack_dirs}:
            old_pack_dirs.append(self.catalog.manifest_path.parent)
        changes = [PackFileChange(path.resolve()) for path in old_pack_dirs]
        for change in changes:
            self._release_pack_media(change)
        pack_music_dir = (
            self.catalog.music_pack.manifest_path.parent
            if self.catalog.music_pack is not None
            else None
        )
        self.music.release_pack_media(pack_music_dir)
        self.music.release_media()
        self.voice.release_media(reset_context=True)
        self._audio_player.clear_cache()
        self.catalog.clear_frame_cache()

        prev_user = self.pet_registry.user_root
        prev_hd = self.pet_registry.hd_root
        prev_uhd = self.pet_registry.uhd_root
        prev_addon = self.pet_registry.addon_root
        prev_music = self.music_packs.music_packs_root
        prev_settings = self._settings
        prev_catalog = self.catalog
        prev_deferred = self._deferred_pet_id
        prev_resolution = self._storage_resolution

        new_user = target / "pets"
        new_hd = target / "hd-packs"
        new_uhd = target / "uhd-packs"
        new_addon = target / "addon-packs"
        new_music = target / "music-packs"
        is_default = target.resolve() == self._default_storage_root.resolve()
        new_configured = "" if is_default else str(target.resolve())

        try:
            self.pet_registry.set_storage_roots(new_user, new_hd, new_uhd, new_addon)
            self.hd_packs.set_hd_root(new_hd)
            self.pet_store.set_storage_roots(new_user, new_hd, new_uhd)
            self.addon_packs.set_addon_root(new_addon)
            self.music_packs.set_music_packs_root(new_music)
            self.music.set_builtin_tracks(load_available_music_library(new_music))
            self._storage_resolution = StorageResolution(
                configured_dir=new_configured,
                active_root=target.resolve(),
                default_root=self._default_storage_root.resolve(),
                is_custom=not is_default,
            )
            self._settings = replace(self._settings, pack_storage_dir=new_configured)
            for change in changes:
                change.finished.set()
            if not self._refresh_pets(notify=False, validate_all=True):
                raise ValueError("无法从新存储路径载入灵伴。")
        except BaseException:
            reload_previous = self.catalog is not prev_catalog
            if reload_previous:
                release = PackFileChange(self.catalog.manifest_path.parent.resolve())
                changes.append(release)
                self._release_pack_media(release)
            self.pet_registry.set_storage_roots(prev_user, prev_hd, prev_uhd, prev_addon)
            if prev_hd is not None:
                self.hd_packs.set_hd_root(prev_hd)
            if prev_user is not None:
                self.pet_store.set_storage_roots(prev_user, prev_hd, prev_uhd)
            if prev_addon is not None:
                self.addon_packs.set_addon_root(prev_addon)
            self.music_packs.set_music_packs_root(prev_music)
            self.music.set_builtin_tracks(load_available_music_library(prev_music))
            self._storage_resolution = prev_resolution
            self._settings = prev_settings
            self._deferred_pet_id = prev_deferred
            for change in changes:
                change.rolled_back = True
                change.finished.set()
                self._pack_changes.discard(change)
            if reload_previous:
                try:
                    self._refresh_pets(notify=False, validate_all=False)
                except Exception:
                    self.logger.exception("Could not reload pets after restoring the previous storage path")
            self._sync_animation_timer_pacing()
            raise

    def _on_storage_migration_completed(self, ok: bool, message: str) -> None:
        if self._shut_down:
            return
        self.ui.refresh(force=True)
        self.ui._status(message)
        if not ok:
            self.tray.show_message(PRODUCT_NAME, message)

    def center_on_cursor_screen(self) -> None:
        try:
            area = self._screens.area_at(QCursor.pos())
        except RuntimeError:
            return
        self._motion.finish_manual_burst(self, snap=False)
        self._move_window(center_position(area, self._pet_size()))
        self.ui.reanchor_popover()
        self._save_window_position()
        self._schedule_save_settings()

    def _dispatch_toggle(self, target: str | None, enabled: bool) -> None:
        if target == "startup_enabled":
            self.startup_manager.set_enabled(enabled)
            return
        if target not in {
            "wander_enabled",
            "gaze_enabled",
            "autonomous_actions_enabled",
            "auto_form_switch_enabled",
            "hover_digits_enabled",
            "always_on_top",
            "sound_enabled",
            "menu_details_enabled",
            "auto_update_check_enabled",
        }:
            raise ValueError(f"unsupported setting toggle: {target}")
        updated = replace(self._settings, **{target: enabled})
        if target in {
            "menu_details_enabled",
            "auto_update_check_enabled",
            "sound_enabled",
            "auto_form_switch_enabled",
        }:
            self._save_settings(updated)
        else:
            self._schedule_save_settings()
        if target in {"menu_details_enabled", "auto_update_check_enabled"}:
            self._settings = updated
            return
        self._settings = updated
        if target == "wander_enabled":
            if not enabled:
                if self._cancel_showcase():
                    self._playback.resume_base(self)
                self._interrupt_wander(reschedule=False)
            self.behavior.set_wander_enabled(enabled)
            self._motion.reset()
            if enabled:
                self._schedule_wander()
            else:
                self.wander_timer.stop()
        elif target == "gaze_enabled":
            self._playback.last_cursor_position = QCursor.pos()
            self._playback.last_cursor_move_ms = self._now_ms()
            self._playback.live_gaze_active = False
            self.gaze_smoother.reset()
            if not enabled:
                self.behavior.request_gaze(None)
        elif target == "autonomous_actions_enabled" and not enabled:
            if not self._form_switch_eligible():
                self.autonomous_timer.stop()
        elif target == "auto_form_switch_enabled":
            self.multiform.set_hold_form(not enabled, self._now_ms())
        elif target == "sound_enabled":
            self._audio_player.set_enabled(enabled)
            self.music.configure(sound_enabled=enabled)
            if not enabled:
                self._on_action_audio_finished()
        elif target == "hover_digits_enabled":
            effective = enabled and self._hook_available
            self._session_hover_digits_enabled = effective
            self.hook.set_enabled(effective)
        elif target == "always_on_top":
            visible = self.window.isVisible()
            attribute = Qt.WidgetAttribute.WA_ShowWithoutActivating
            previous = self.window.testAttribute(attribute)
            self.window.setAttribute(attribute, True)
            try:
                self.window.setWindowFlag(Qt.WindowType.WindowStaysOnTopHint, enabled)
                if visible:
                    self.window.show()
                    self.ui.pet_flags_changed()
            finally:
                self.window.setAttribute(attribute, previous)
        self._sync_gaze_timer()
        self._render_current_frame()
        self._schedule_autonomous()

    def _digit_pressed(self, digit: int) -> None:
        if self.ui.focus_blocks_digits:
            return
        if digit not in KEY_TO_ACTION:
            raise ValueError(f"unsupported digit: {digit}")
        action = self.catalog.hotkey_action(digit)
        if action is not None:
            self.window.cancel_pending_click()
            self.trigger_action(action)

    def _hook_failed(self, message: str) -> None:
        error = getattr(self.hook, "last_error", None) or message
        self.logger.error("Keyboard hook failed: %s", error)
        self._disable_hook_for_session(error)

    def _disable_hook_for_session(self, error: object) -> None:
        del error
        self._hook_available = False
        self._session_hover_digits_enabled = False
        self._sync_gaze_timer()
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
        return not self.ui.focus_blocks_digits and self.hover_snapshot.hit_test()

    @property
    def _alpha_cache(self) -> BodyAlphaCache:
        return self._presentation.alpha_cache

    def _refresh_hover_snapshot(self, cursor: QPoint | None = None) -> None:
        self._presentation.refresh_hover_snapshot(cursor or QCursor.pos())

    def _alpha_bytes(self, frame: RenderedFrame) -> tuple[bytes, int]:
        return self._presentation.alpha_bytes(frame)

    @contextmanager
    def _recover_atlas_errors(self) -> Iterator[None]:
        try:
            yield
        except AtlasFrameError as error:
            self._pause_failed_playback(error)

    def _pause_failed_playback(self, error: AtlasFrameError) -> None:
        self.animation_timer.stop()
        self._cancel_playback_preload(resume_pacing=False)
        self.voice.release_media()
        now_ms = self._now_ms()
        self.logger.warning("Cannot play pet %s, atlas %s: %s", self.catalog.pet_id, error.atlas_id, error)
        self.gaze_timer.stop()
        self.wander_timer.stop()
        self.autonomous_timer.stop()
        self._cancel_showcase()
        self._motion.reset()
        self._motion.finish_manual_burst(self, snap=False)
        self._playback.fixed_look_degrees = None
        self._playback.live_gaze_active = False
        self.gaze_smoother.reset()
        self.behavior.request_gaze(None)
        self._hard_cancel_runtime(show_cleanup=False)
        self.behavior.manual_finished()

        form = self._current_form()
        frame = self._default_idle_frame
        if form != self.catalog.default_form:
            idle = self.catalog.idle_action_for(form)
            try:
                frame = self.catalog.rendered_frame(idle, 0, self._effects_quality())
            except AtlasFrameError:
                self.multiform.request_form(
                    self.catalog.default_form,
                    now_ms=now_ms,
                    hold_form=not self._settings.auto_form_switch_enabled,
                    switch_mode="instant",
                )
        self._paused_idle_frame = frame
        self._playback.start(self.catalog.idle_action_for(self._current_form()), now_ms)
        self._stop_action_audio()
        self._presentation.displayed_frame = None
        self._show_frame(frame)
        self.tray.show_message(
            PRODUCT_NAME,
            f"无法读取「{self.catalog.display_name}」的图集 {error.atlas_id}。"
            "已暂停播放，修复后可重新扫描宠物。",
        )

    def _animation_tick(self, *, surface_arrived: bool = False) -> None:
        if (not self._shut_down and self._paused_idle_frame is None
                and not self._pack_media_blocked(self.catalog.manifest_path)):
            now = self._now_ms()
            deadline = self._animation_deadline
            if not surface_arrived and deadline is not None and 0 < deadline - now <= 3:
                now = deadline
            with self._recover_atlas_errors(), self.window.presentation_tick():
                self._playback.tick(self, now)
            self._sync_animation_timer_pacing(now)

    def _sync_gaze_timer(self) -> None:
        if self._started and (self._settings.gaze_enabled or self.settings.hover_digits_enabled):
            if not self.gaze_timer.isActive():
                self.gaze_timer.start()
        else:
            self.gaze_timer.stop()

    def _sync_animation_timer_pacing(self, presented_at: int | None = None) -> None:
        if (not self._started or self._shut_down or self._paused_idle_frame is not None
                or self.window.presentation_active
                or self._pack_media_blocked(self.catalog.manifest_path)
                or (self._pending_playback is not None and self._playback._visible_speech is None)):
            return
        now = self._now_ms()
        if presented_at is None:
            reference = now
        else:
            deadline = self._animation_deadline
            if deadline is not None and 0 < presented_at - deadline <= 4:
                reference = deadline
            else:
                reference = presented_at
            reference = max(reference, self.timeline.started_ms)
        delay = self._playback.next_frame_delay_ms(self, reference)
        self._animation_deadline = reference + delay
        minimum_delay = 4 if self._playback._visible_speech is not None else 1
        self.animation_timer.start(max(minimum_delay, self._animation_deadline - now))

    def _cap_to_native(self) -> bool:
        return bool(getattr(self.window, "hardware_accelerated", False))

    def _resident_budget_bytes(self) -> int:
        return self._preloader.surface_cache.resident_budget_bytes

    def _sync_resident_form(self, form_key: str) -> None:
        if self._last_resident_form is not None and self._last_resident_form != form_key:
            self._preloader.demote_resident_except(
                tag_predicate=lambda tag: isinstance(tag, tuple) and len(tag) >= 1 and tag[0] == form_key
            )
        self._last_resident_form = form_key

    @property
    def _pending_playback(self) -> PlaybackOwner | None:
        pending = self._pending_transaction
        return pending.owner if pending is not None else None

    @property
    def _pending_action(self) -> ActionKey | None:
        pending = self._pending_transaction
        return pending.action if pending is not None else None

    def _cancel_playback_preload(self, *, resume_pacing: bool = True, superseded: bool = False) -> None:
        pending, self._pending_transaction = self._pending_transaction, None
        self._playback_token += 1
        self._stream_request = None
        self._active_strip_action = None
        self._strip_coverage = None
        self._preloader.cancel()
        if pending is not None and not superseded:
            self._playback.abort_pending_playback(self, pending.owner, settle=False)
        if resume_pacing:
            self._sync_animation_timer_pacing()

    def _strip_action_context(
        self, visual_action: ActionKey, overlay: tuple[str, str] | None,
    ) -> tuple[ActionKey, tuple[str, str] | None]:
        effect = self.catalog.form_transition_effect
        if effect is not None and overlay is not None:
            visual_action = effect.action
        elif effect is not None and visual_action == effect.action and self._playback._preview_clip:
            overlay = (self._current_form(), self._current_form())
        definition = self.catalog.definition(visual_action)
        return definition.mirror_of or visual_action, overlay

    def _set_strip_context(self, visual_action: ActionKey, overlay: tuple[str, str] | None) -> None:
        context = self._strip_action_context(visual_action, overlay)
        if context != self._active_strip_action:
            if self._active_strip_action is not None:
                self._preloader.cancel_strip_work()
            self._active_strip_action = context
            self._strip_coverage = None

    def _ready_surface(
        self, identity: object, scale: int, dpr: float, cap: bool, *, resident: bool = False,
        action: ActionKey | None = None,
    ) -> tuple[RenderedFrame, QImage, QImage | None] | None:
        target = (identity, scale, round(dpr * 1000), cap)
        if self._opening_surface is not None and self._opening_surface[0] == target:
            return self._opening_surface[1]
        return self._preloader.ready_frame(
            identity, scale, dpr, cap_to_native=cap, resident=resident,
            priority=self.catalog.resident_priority(action) if resident else 0,
            tag=(self._current_form(), self._effects_quality(), action) if resident else None,
        )

    def _present_opening(self, transaction: PlaybackTransaction, ready) -> None:
        # Hold the exact pixels across the callback, even if lookahead evicts their cache entry.
        previous = self._opening_surface
        if ready is not None:
            key = (transaction.opening_identity, *transaction.target[:3])
            self._opening_surface = key, ready
        try:
            with self.window.presentation_tick():
                self._playback.last_tick_ms = self._now_ms()
                transaction.start()
        finally:
            self._opening_surface = previous
        self._sync_animation_timer_pacing()

    def _start_when_ready(
        self, action: ActionKey, owner: PlaybackOwner, start: Callable[[], None],
        *, overlay: tuple[str, str] | None = None,
    ) -> None:
        """Reserve one playback owner until its exact opening pose is available."""
        catalog = self.catalog
        if self._shut_down or self._paused_idle_frame is not None or self._pack_media_blocked(catalog.manifest_path):
            self._playback.abort_pending_playback(self, owner, settle=False)
            return
        previous = self._pending_transaction
        self._playback_token += 1
        self._pending_transaction = None
        if self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}:
            self._playback.abort_pending_playback(self, owner, settle=False)
            return
        quality = self._effects_quality()
        form = self._current_form()
        self._sync_resident_form(form)
        if overlay is None and self._playback._preview_clip and catalog.form_transition_effect is not None:
            if action == catalog.form_transition_effect.action:
                overlay = (form, form)
        if overlay is None:
            visual = action
            decode = partial(catalog.preload_action_atlases, action, quality)
            needs_decode = catalog.needs_async_preload(action, quality)
        else:
            visual = catalog.form_transition_effect.action
            decode = partial(catalog.preload_transition_atlases, *overlay, quality)
            needs_decode = catalog.needs_async_transition_preload(*overlay, quality)
        self._set_strip_context(visual, overlay)
        scale = self._settings.scale_percent
        dpr = max(1.0, float(self.window.devicePixelRatioF()))
        cap = self._cap_to_native()
        streaming = self._started and self._preview_scale_percent is None and catalog.streams_action(visual)
        resident = streaming and overlay is None and catalog.prefers_resident_surfaces(
            visual, scale, dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap,
        )
        cell = catalog.strip_surface_key(visual, 0, quality) if streaming else None
        opening_identity = None
        ready = None
        if streaming:
            self._preloader.retarget(scale, dpr, cap_to_native=cap)
            opening_identity = (cell if cell is not None and overlay is None else
                                catalog.frame_request_key(visual, 0, quality, overlay=overlay))
            ready = self._ready_surface(opening_identity, scale, dpr, cap, resident=resident, action=visual)
        transaction = PlaybackTransaction(
            self._playback_token, catalog, owner, action, overlay, start, opening_identity,
            (scale, round(dpr * 1000), cap, quality),
        )
        if ready is not None or (not streaming and not needs_decode):
            if previous is not None:
                self._preloader.cancel_opening()
            self._present_opening(transaction, ready)
            return
        self._pending_transaction = transaction
        self.animation_timer.stop()
        self._animation_deadline = None
        self._stop_action_audio()
        if not streaming:
            self._preloader.request(decode, transaction)
            return
        if cell is not None and (overlay is None or catalog.can_batch_transition(quality)):
            _, _, atlas, row, col, _ = cell
            self._request_strip_row(visual, atlas, row, col, scale, dpr, quality, resident=resident,
                                    overlay=overlay, opening=transaction)
            if overlay is None:
                self._queue_strip_batches(visual, 0, scale, dpr, quality, resident=resident)
            else:
                self._queue_transition_batches(*overlay, 0, scale, dpr, quality)
        else:
            render = partial(catalog.preload_frame, visual, 0, quality, overlay=overlay,
                             scale_percent=scale, screen_dpr=dpr, cap_to_native=cap)
            self._preloader.request(
                decode, transaction, prescale=(opening_identity, render, scale, dpr),
                resident=resident, priority=catalog.resident_priority(visual) if resident else 0,
                tag=(form, quality, visual), cap_to_native=cap,
            )
            self._queue_action_rows(visual, 0, quality)

    def _watch_stream_frame(self, key: object, scale: int, dpr: float, cap: bool) -> None:
        self._stream_request = (key, scale, round(dpr * 1000), cap)
        self._preloader.watch_frame(key, scale, dpr, cap_to_native=cap)

    def _on_stream_frame_ready(self, generation: int, key: object) -> None:
        if (key == self._stream_request and generation == self._preloader.generation
                and self._pending_transaction is None and not self.window.presentation_active):
            # A late row can still paint its current pose before the following source deadline.
            self._animation_tick(surface_arrived=True)

    def _on_stream_frame_failed(self, generation: int, key: object, error: object) -> None:
        if (not self._shut_down and generation == self._preloader.generation
                and key == self._stream_request and isinstance(error, AtlasFrameError)):
            self._pause_failed_playback(error)

    def _on_preload_finished(
        self, generation: int, payload: object, error: object
    ) -> None:
        pending = self._pending_transaction
        if (pending is None or payload is not pending or pending.token != self._playback_token
                or pending.catalog is not self.catalog or self._shut_down or self._paused_idle_frame is not None):
            return
        self._pending_transaction = None
        if self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}:
            self._playback.abort_pending_playback(self, pending.owner, settle=False)
            return
        with self._recover_atlas_errors():
            if isinstance(error, AtlasFrameError):
                raise error
            scale = self._settings.scale_percent
            dpr = max(1.0, float(self.window.devicePixelRatioF()))
            cap = self._cap_to_native()
            current_target = (scale, round(dpr * 1000), cap, self._effects_quality())
            if (pending.opening_identity is not None and pending.target != current_target
                    and self._preview_scale_percent is None
                    and (error is None or isinstance(error, PreloadCancelled))):
                self._start_when_ready(pending.action, pending.owner, pending.start, overlay=pending.overlay)
                return
            ready = None
            if error is None and generation == self._preloader.generation:
                if pending.opening_identity is not None and self._preview_scale_percent is None:
                    ready = self._ready_surface(pending.opening_identity, scale, dpr, cap)
                if pending.opening_identity is None or ready is not None:
                    self._present_opening(pending, ready)
                    return
            if error is not None and not isinstance(error, PreloadCancelled):
                self.logger.warning("Could not prepare opening frame for %s: %s", pending.action, error)
            self._playback.abort_pending_playback(self, pending.owner)
            self._sync_animation_timer_pacing()

    def _advance_manual(self, now_ms: int) -> None:
        self._playback.advance_manual(self, now_ms)

    def _adjusted_animation_time(self, now_ms: int) -> int:
        return self._playback.adjusted_time(self, now_ms)

    def _resolve_manual_burst_action(
        self, definition: PetActionDefinition
    ) -> ActionKey:
        return self._motion.resolve_manual_burst_action(self, definition)

    def _prepare_manual_burst(self, definition: PetActionDefinition) -> None:
        self._motion.prepare_manual_burst(self, definition)

    def _advance_manual_burst(
        self, adjusted_now: int, definition: PetActionDefinition
    ) -> None:
        elapsed_ms = max(0, adjusted_now - self.timeline.started_ms)
        self._motion.advance_manual_burst(self, elapsed_ms, definition)

    def _advance_wander(self, now_ms: int, delta_seconds: float) -> None:
        self._playback.advance_wander(self, now_ms, delta_seconds)

    def _gaze_tick(self) -> None:
        if self._paused_idle_frame is None and not self._pack_media_blocked(self.catalog.manifest_path):
            with self._recover_atlas_errors():
                self._playback.gaze_tick(self, QCursor.pos(), cursor_angle)

    def _render_base(self, now_ms: int) -> None:
        self._playback.render_base(self, now_ms)

    def _render_current_frame(self) -> None:
        if self._pack_media_blocked(self.catalog.manifest_path):
            return
        if self._paused_idle_frame is not None:
            self._show_frame(self._paused_idle_frame)
        else:
            self._playback.render_current_frame(self)

    def _resume_base_mode(self) -> None:
        self._playback.resume_base(self)

    def _effects_quality(self) -> str:
        return getattr(self._settings, "effects_quality", "full")

    def _effective_scale_percent(self) -> int:
        if self._preview_scale_percent is not None:
            return self._preview_scale_percent
        return self._settings.scale_percent

    def preview_scale(self, percent: int) -> None:
        """Live-preview a pet scale while dragging a slider without rebuilding UI or saving."""
        clamped = clamp_scale_percent(int(percent))
        if self._shut_down or self._preview_scale_percent == clamped:
            return
        if self._preview_scale_percent is None:
            self._preview_scale_anchor = self.window.global_anchor()
        self._preview_scale_percent = clamped
        self._rescale_current_frame()
        try:
            area = self._current_screen_area()
            position = clamp_position(self._pet_position(), self._pet_size(), area)
            self._move_window(position)
        except RuntimeError:
            pass

    def clear_scale_preview(self) -> None:
        if self._preview_scale_percent is None:
            return
        self._preview_scale_percent = None
        anchor, self._preview_scale_anchor = self._preview_scale_anchor, None
        dpr = max(1.0, float(self.window.devicePixelRatioF()))
        self._preloader.retarget(self._settings.scale_percent, dpr, cap_to_native=self._cap_to_native())
        self._rescale_current_frame(async_rehydrate=self._started)
        if anchor is not None:
            self.window.move_anchor(anchor)
            self._refresh_hover_snapshot()
            self.ui.reanchor_popover()

    def _rescale_current_frame(self, *, async_rehydrate: bool = False) -> None:
        frame = self.window.current_frame
        if frame is None or self._pack_media_blocked(self.catalog.manifest_path):
            return
        with self._recover_atlas_errors():
            self._presentation.displayed_frame = None
            if (
                async_rehydrate
                and self._preview_scale_percent is None
                and frame.native_size is not None
                and (frame.image.width(), frame.image.height()) != frame.native_size
                and len(frame.identity) >= 4
                and frame.identity[0] == self.catalog.pet_id
            ):
                # Resize immediately from the displayed surface (0 ms disk I/O), then
                # let the active streaming worker refresh the crisp surface asynchronously.
                self._presentation.show_frame(frame, self._effective_scale_percent(), preview=True)
                self._refresh_hover_snapshot()
                self._render_current_frame()
                return
            self._show_frame(frame)

    def _show_frame(
        self, frame: RenderedFrame, *, prescaled: QImage | None = None, prescaled_mask: QImage | None = None,
    ) -> None:
        previous = self._presentation.displayed_frame
        self._presentation.show_frame(
            frame, self._effective_scale_percent(),
            preview=self._preview_scale_percent is not None, prescaled=prescaled, prescaled_mask=prescaled_mask,
        )
        if previous == self._presentation.displayed_frame:
            return
        self._refresh_hover_snapshot()
        self._schedule_row_lookahead(frame)

    def _show_action_frame(
        self, action: ActionKey, index: int, *, overlay: tuple[str, str] | None = None,
        loop: bool | None = None, synchronous: bool = False,
    ) -> bool:
        """Return whether the requested pose is on screen, including a held source frame."""
        catalog = self.catalog
        quality = self._effects_quality()
        visual_action = catalog.form_transition_effect.action if overlay is not None else action
        self._stream_request = None
        if self._started and catalog.streams_action(visual_action):
            if self._preview_scale_percent is None:
                scale = self._settings.scale_percent
                dpr = max(1.0, float(self.window.devicePixelRatioF()))
                cap = self._cap_to_native()
                current_form = self._current_form()
                self._sync_resident_form(current_form)
                self._preloader.retarget(scale, dpr, cap_to_native=cap)
                self._set_strip_context(visual_action, overlay)
                dpr_key = round(dpr * 1000)
                cell = catalog.strip_surface_key(visual_action, index, quality)
                simple_strip = overlay is None and cell is not None
                batch_transition = overlay is not None and cell is not None and catalog.can_batch_transition(quality)
                resident = (
                    overlay is None
                    and catalog.prefers_resident_surfaces(
                        visual_action, scale, dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap
                    )
                )
                if simple_strip or batch_transition:
                    display_key = catalog.frame_request_key(visual_action, index, quality, overlay=overlay)
                    key = cell if simple_strip else display_key
                    displayed = self._presentation.displayed_frame == (display_key, scale, dpr_key)
                    ready = self._ready_surface(key, scale, dpr, cap, resident=resident, action=visual_action)
                    coverage = (self._active_strip_action, quality, cell[2:4], scale, dpr_key, cap, loop, resident)
                    if coverage != self._strip_coverage or ready is None:
                        self._strip_coverage = coverage
                        if simple_strip:
                            self._queue_strip_batches(visual_action, index, scale, dpr, quality, loop=loop,
                                                      resident=resident)
                        else:
                            self._queue_transition_batches(*overlay, index, scale, dpr, quality)
                    if displayed:
                        return True
                    if ready is not None:
                        frame, scaled, mask = ready
                        if simple_strip:
                            frame = catalog.make_strip_rendered_frame(visual_action, index, quality, scaled)
                            if mask is not None and frame.mirrored:
                                mask = mask.flipped(Qt.Orientation.Horizontal)
                        self._show_frame(frame, prescaled=scaled, prescaled_mask=mask)
                        return True
                    if not synchronous:
                        self._watch_stream_frame(key, scale, dpr, cap)
                        return False
                else:
                    key = catalog.frame_request_key(visual_action, index, quality, overlay=overlay)
                    ready = self._ready_surface(key, scale, dpr, cap, resident=resident, action=visual_action)
                    target = (key, scale, dpr_key)
                    displayed = self._presentation.displayed_frame == target
                    priority = catalog.resident_priority(visual_action) if resident else 0
                    tag = (current_form, quality, visual_action)
                    upcoming_indices = catalog.upcoming_frame_indices(
                        visual_action, index, loop=loop, lookahead_frames=16,
                    )
                    window_keys = [key]
                    upcoming_keys: list[tuple[int, tuple[object, ...]]] = []
                    for upcoming in upcoming_indices:
                        next_key = catalog.frame_request_key(visual_action, upcoming, quality, overlay=overlay)
                        window_keys.append(next_key)
                        upcoming_keys.append((upcoming, next_key))
                    self._preloader.prune_frames(window_keys, scale, dpr, cap_to_native=cap)
                    need_strips = ready is None
                    for offset, (upcoming, next_key) in enumerate(upcoming_keys):
                        if self._preloader.is_frame_cached(next_key, scale, dpr, cap_to_native=cap):
                            continue
                        need_strips = True
                        self._preloader.request_frame(
                            next_key,
                            partial(
                                catalog.preload_frame,
                                visual_action, upcoming, quality, overlay=overlay,
                                scale_percent=scale, screen_dpr=dpr, cap_to_native=cap,
                            ),
                            scale, dpr,
                            urgent=(ready is not None and offset == 0),
                            resident=resident,
                            priority=priority,
                            tag=tag,
                            cap_to_native=cap,
                        )
                    if ready is not None:
                        if need_strips:
                            self._queue_action_rows(visual_action, index, quality, loop=loop)
                        frame, scaled, mask = ready
                        self._show_frame(frame, prescaled=scaled, prescaled_mask=mask)
                        return True
                    if displayed:
                        if need_strips:
                            self._queue_action_rows(visual_action, index, quality, loop=loop)
                        return True
                    if not synchronous:
                        self._watch_stream_frame(key, scale, dpr, cap)
                        self._preloader.request_frame(
                            key,
                            partial(
                                catalog.preload_frame,
                                visual_action, index, quality, overlay=overlay,
                                scale_percent=scale, screen_dpr=dpr, cap_to_native=cap,
                            ),
                            scale, dpr,
                            urgent=True,
                            resident=resident,
                            priority=priority,
                            tag=tag,
                            cap_to_native=cap,
                        )
                        self._queue_action_rows(visual_action, index, quality, loop=loop)
            if not synchronous:
                return False
        frame = (catalog.transition_frame(*overlay, index, quality) if overlay is not None
                 else catalog.rendered_frame(action, index, quality))
        self._show_frame(frame)
        return True

    def _schedule_row_lookahead(self, frame: RenderedFrame) -> None:
        if self._shut_down or self._paused_idle_frame is not None:
            return
        ident = frame.identity
        if not isinstance(ident, tuple) or len(ident) < 4 or ident[0] != self.catalog.pet_id:
            return
        action = ident[1]
        if action == "formTransitionEffect" and len(ident) >= 7:
            action = ident[4]
            frame_index = ident[5]
            quality = ident[6]
        else:
            quality = ident[2]
            frame_index = ident[3]
        if not isinstance(frame_index, int) or not isinstance(quality, str):
            return
        if self.catalog.streams_action(action):
            return
        self._queue_action_rows(action, frame_index, quality)

    def _strip_job_key(self, action, overlay, atlas, row, scale, dpr, quality, cap):
        context = self._strip_action_context(action, overlay)
        return id(self.catalog), context, quality, atlas, row, scale, round(dpr * 1000), cap

    def _request_strip_row(
        self, action: ActionKey, atlas: str, row: int, col: int, scale: int, dpr: float, quality: str,
        *, resident: bool, overlay: tuple[str, str] | None = None, opening: PlaybackTransaction | None = None,
        pinned: bool = False, urgent: bool = False,
    ) -> None:
        catalog = self.catalog
        cap = self._cap_to_native()
        key = self._strip_job_key(action, overlay, atlas, row, scale, dpr, quality, cap)
        if overlay is None:
            decoder = partial(catalog.decode_strip_batch, action, use_canonical_mirror=True)
        else:
            decoder = partial(catalog.decode_transition_strip_batch, *overlay)

        def decode(is_current, on_frame, on_decoded):
            return decoder(atlas, row, scale, dpr, quality, start_col=col, cap_to_native=cap,
                           is_current=is_current, on_frame=on_frame, on_decoded=on_decoded)

        options = dict(
            resident=resident, priority=catalog.resident_priority(action) if resident else 0,
            tag=(self._current_form(), quality, action), decode_bytes=catalog.strip_decode_bytes(atlas),
            surface_bytes=catalog.strip_surface_bytes(action, scale, dpr, quality, cap_to_native=cap),
            frame_identities=catalog.row_frame_identities(action, atlas, row, quality, canonical=True, overlay=overlay),
            cap_to_native=cap, stagger_decode=True,
        )
        if opening is None:
            self._preloader.request_strip_batch(key, decode, scale, dpr, stream_publish=True, pinned=pinned,
                                                urgent=urgent, **options)
        else:
            self._preloader.request_opening_strip_batch(
                key, decode, opening, scale, dpr, opening_identity=opening.opening_identity, **options,
            )

    def _queue_strip_batches(
        self, action: ActionKey, frame_index: int, scale: int, dpr: float, quality: str,
        *, loop: bool | None = None, resident: bool = False,
    ) -> None:
        self._queue_strip_horizon(action, frame_index, scale, dpr, quality, loop=loop, resident=resident)

    def _queue_transition_batches(
        self, from_form: str, to_form: str, frame_index: int, scale: int, dpr: float, quality: str,
    ) -> None:
        effect = self.catalog.form_transition_effect
        if effect is not None:
            self._queue_strip_horizon(effect.action, frame_index, scale, dpr, quality, overlay=(from_form, to_form))

    def _queue_strip_horizon(
        self, action: ActionKey, frame_index: int, scale: int, dpr: float, quality: str,
        *, overlay: tuple[str, str] | None = None, loop: bool | None = None, resident: bool = False,
    ) -> None:
        catalog = self.catalog
        cap = self._cap_to_native()
        cache = self._preloader.surface_cache
        horizon: list[tuple[str, int]] = []
        args = dict(
            is_cached=lambda identity: self._preloader.is_frame_cached(identity, scale, dpr, cap_to_native=cap),
            available_stream_bytes=cache.max_bytes if resident else max(1, cache.available_stream_bytes()),
            cap_to_native=cap, horizon_out=horizon,
        )
        if overlay is None:
            plans = catalog.upcoming_strip_batch_plans(
                action, frame_index, scale, dpr, quality, loop=loop, use_canonical_key=True, **args,
            )
        else:
            plans = catalog.upcoming_transition_batch_plans(*overlay, frame_index, scale, dpr, quality, **args)
        if horizon:
            self._preloader.prune_strip_batches(
                self._strip_job_key(action, overlay, atlas, row, scale, dpr, quality, cap) for atlas, row in horizon
            )
        cell = catalog.strip_surface_key(action, frame_index, quality)
        for atlas, row, col in plans:
            row_resident = resident or (
                overlay is None and self._is_idle_opening_row(action, atlas, row, quality)
            )
            self._request_strip_row(
                action, atlas, row, col, scale, dpr, quality, resident=row_resident, overlay=overlay,
                urgent=cell is not None and cell[2:5] == (atlas, row, col),
            )

    def _is_idle_opening_row(self, action: ActionKey, atlas: str, row: int, quality: str) -> bool:
        if action != self.catalog.idle_action_for(self._current_form()):
            return False
        rows = self.catalog._row_frame_map(action, quality)
        return (atlas, row) in islice(rows.keys(), 2)

    def _prefetch_action_opening(
        self, action: ActionKey | None, *, row_count: int = 2, pin_resident: bool = False
    ) -> None:
        """Protect opening physical rows across takeoff and action-end -> idle handoffs."""
        catalog = self.catalog
        if (action is None or not self._started or self._shut_down or self._paused_idle_frame is not None
                or self._preview_scale_percent is not None or self._pack_media_blocked(catalog.manifest_path)
                or action not in catalog.action_ids):
            return
        quality = self._effects_quality()
        if not catalog.streams_action(action) or catalog._simple_strip_layer(action, quality) is None:
            self._queue_action_rows(action, 0, quality)
            return
        scale = self._settings.scale_percent
        dpr = max(1.0, float(self.window.devicePixelRatioF()))
        cap = self._cap_to_native()
        resident = pin_resident or catalog.prefers_resident_surfaces(
            action, scale, dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap,
        )
        rows = catalog._row_frame_map(action, quality)
        for idx, ((atlas, row), entries) in enumerate(islice(rows.items(), max(1, row_count))):
            identities = catalog.row_frame_identities(action, atlas, row, quality, canonical=True)
            if all(self._preloader.is_frame_cached(key, scale, dpr, cap_to_native=cap) for key in identities):
                continue
            self._request_strip_row(
                action, atlas, row, entries[0][2], scale, dpr, quality,
                resident=(resident if idx < 2 else (resident and not pin_resident)),
                pinned=True,
            )

    def _queue_action_rows(
        self, action: ActionKey, frame_index: int, quality: str, *, loop: bool | None = None
    ) -> None:
        catalog = self.catalog
        rows = (
            catalog.upcoming_rows_for_action(action, frame_index, quality)
            if loop is None
            else catalog.upcoming_rows_for_action(action, frame_index, quality, loop=loop)
        )
        for aid, row in rows:
            self._preloader.request_lookahead((id(catalog), aid, row), partial(catalog.preload_row, aid, row))

    def _nearest_rendered_look_frame(self, degrees: float) -> RenderedFrame:
        nearest = self._presentation.nearest_look_degrees(
            self.catalog.look_degrees_for(self._current_form()), degrees
        )
        return self._rendered_look_frame_for(nearest)

    def _rendered_look_frame_for(self, degrees: float) -> RenderedFrame:
        return self.catalog.look_frame_for(
            self._current_form(), degrees, self._effects_quality()
        )

    def _schedule_wander(self) -> None:
        if self._paused_idle_frame is None:
            self._playback.schedule_wander(self)

    def _autonomous_eligible(self) -> bool:
        return self._playback.autonomous_eligible(self)

    def _form_switch_eligible(self) -> bool:
        return self._playback.form_switch_eligible(self)

    def _try_due_form_switch(self, now_ms: int) -> bool:
        return self._playback.try_due_form_switch(self, now_ms) is True

    def _schedule_autonomous(self) -> None:
        if self._paused_idle_frame is None:
            self._playback.schedule_autonomous(self)

    def _autonomous_timeout(self) -> None:
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                self._playback.autonomous_timeout(self)

    def _defer_autonomous(self) -> None:
        self._playback.defer_autonomous(self)

    def _choose_random_action(self) -> ActionKey | None:
        return self._playback.choose_random_action(self, manual=True)

    def _interrupt_wander(self, *, reschedule: bool) -> bool:
        return self._playback.interrupt_wander(self, reschedule=reschedule)

    def _begin_drag(self) -> None:
        self.window.cancel_pending_click()
        self.clear_scale_preview()
        was_speaking = self._playback.speaking_action is not None
        self.voice.release_media()
        if was_speaking:
            with self._recover_atlas_errors():
                self._render_current_frame()
        self._cancel_playback_preload(resume_pacing=False)
        self._stop_action_audio()
        self._cancel_showcase()
        self._interrupt_wander(reschedule=False)
        self.autonomous_timer.stop()
        self._hard_cancel_runtime()
        if self.behavior.current_action is not None:
            self.behavior.manual_finished()
            self._playback.start(
                self.catalog.idle_action_for(self._current_form()), self._now_ms()
            )
        self._motion.finish_manual_burst(self, snap=False)
        self.behavior.begin_drag()
        self._sync_animation_timer_pacing()

    def _drag_to(self, target: QPoint) -> None:
        self.window.move_pet(QPointF(target))
        self._refresh_hover_snapshot()
        self._save_window_position()
        self._schedule_save_settings()

    def _finish_drag(self, target: QPoint) -> None:
        self.window.move_pet(QPointF(target))
        area = self._current_screen_area()
        clamped = clamp_position(
            self._pet_position(),
            self._pet_size(),
            area,
        )
        self._move_window(clamped)
        self._save_window_position()
        self._schedule_save_settings()
        self.behavior.end_drag()
        self._schedule_wander()
        self._defer_autonomous()
        self._schedule_autonomous()
        self._sync_animation_timer_pacing()

    def _restore_position(self) -> None:
        screens, primary_name = self._screen_rectangles()
        _, position = restore_window_position(
            self._settings, screens, primary_name, self._pet_size()
        )
        self._move_window(position)

    def _save_window_position(self) -> None:
        self._settings = self._screens.save_position(
            self.window.body_global_rect(), self._settings
        )

    def _screen_rectangles(self) -> tuple[dict[str, Rect], str]:
        return self._screens.rectangles()

    def _name_for_screen(self, target: object) -> str:
        return self._screens.name_for_screen(target)

    _rect_from_qrect = staticmethod(rect_from_qrect)

    def _current_screen_area(self) -> Rect:
        return self._screens.area_at(self.window.body_global_rect().center().toPoint())

    def _screen_added(self, screen: object) -> None:
        self._connect_screen(screen)
        self._recover_window_visibility()

    def _screen_removed(self, screen: object) -> None:
        del screen
        self.ui.close_popover()
        QTimer.singleShot(0, self._recover_window_visibility)

    def _connect_screen(self, screen: object) -> None:
        screen.availableGeometryChanged.connect(self._recover_window_visibility)

    def _recover_window_visibility(self, *args: object) -> None:
        del args
        self._motion.finish_manual_burst(self, snap=False)
        cancelled = self._cancel_showcase()
        self._interrupt_wander(reschedule=False)
        try:
            area = self._current_screen_area()
        except RuntimeError:
            return
        position = clamp_position(
            self._pet_position(),
            self._pet_size(),
            area,
        )
        self._move_window(position)
        self.ui.reanchor_popover()
        if cancelled:
            self._playback.resume_base(self)
        else:
            self._schedule_wander()

    def _move_window(self, position: Point) -> None:
        previous = self.window.pet_position()
        self.window.move_pet(QPointF(position.x, position.y))
        if self.window.pet_position() != previous:
            self._refresh_hover_snapshot()

    def _pet_size(self) -> Size:
        size = self.window.pet_size()
        return Size(size.width(), size.height())

    def _pet_position(self) -> Point:
        position = self.window.pet_position()
        return Point(position.x(), position.y())

    def _preload_catalog_audio(self) -> None:
        path = next(self._pending_audio, None)
        if path is None:
            self._audio_warmup.stop()
        else:
            self._audio_player.preload(path)
            self._audio_warmup.start(100)

    def _warm_next_preview(self) -> None:
        if self._shut_down:
            return
        previews = self._pet_snapshot.previews
        if self._preview_job is not None:
            store, pending, result = self._preview_job
            if not result.done():
                return
            self._preview_job = None
            if store is previews and not self._preview_blocked(pending):
                try:
                    image = result.result()
                except Exception:
                    self.logger.exception("Could not warm preview for %s", pending.source.pet_id)
                    image = None
                store.finish_pending(pending, image)
                self.ui.refresh(force=True)
        pending = previews.next_pending()
        if pending is None:
            self._preview_warmup.stop()
        elif not self._preview_blocked(pending):
            self._preview_job = previews, pending, self._preview_worker.submit(pending.load_icon)

    def _preview_blocked(self, pending: _PendingPreview) -> bool:
        return self._pack_media_blocked(pending.source.manifest) or self._pack_media_blocked(pending.source.atlas)

    @staticmethod
    def _catalog_audio_paths(catalog: AnimationCatalog) -> Iterator[Path]:
        for action_id in catalog.action_ids:
            definition = catalog.definition(action_id)
            if definition.audio_path is not None:
                yield definition.audio_path

    def _on_timeline_action_started(self, action: ActionKey) -> None:
        if hasattr(self, "ui"):
            self.ui.runtime_changed()
        if (not self._started or self._shut_down or self._paused_idle_frame is not None
                or self._pack_media_blocked(self.catalog.manifest_path)):
            return
        if self._pending_playback is None and action in self.catalog.action_ids:
            self._set_strip_context(action, self.multiform.transition_overlay)
        try:
            if self._action_has_dedicated_audio(action):
                definition = self.catalog.definition(action)
                sounded = self._audio_player.play(
                    definition.audio_path, volume=definition.audio_volume, loop=definition.audio_loop,
                )
                self._sounding_action = action if sounded is not False else None
                self._sync_music_ducking()
            else:
                self._stop_action_audio()
        except Exception:
            self._on_action_audio_finished()
            self.logger.exception("Could not update audio for action %s", action)

    def _effective_action_weight(self, action: ActionKey, default_weight: int) -> int:
        return self._settings.overrides_for(self.catalog.pet_id).action_weights.get(
            action, default_weight
        )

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
        target_tier = self._normalize_pack_tier(tier)
        if target_tier == "uhd" and not self._has_uhd_pack(pet_id):
            raise ValueError("尚未下载该灵伴的超清资源包。")
        if target_tier == "hd" and not self._has_hd_pack(pet_id):
            raise ValueError("尚未下载该灵伴的高清资源包。")
        if target_tier == "standard" and not self._has_standard_pack(pet_id):
            return
        self._refresh_pets(notify=False, tier_change=(pet_id, target_tier))

    def _save_tier_preference(self, pet_id: str, tier: str) -> None:
        target_tier = self._normalize_pack_tier(tier)
        hd_current = self._settings.hd_pack_pets
        uhd_current = self._settings.uhd_pack_pets
        if target_tier == "uhd":
            hd_selected = hd_current - {pet_id}
            uhd_selected = uhd_current | {pet_id}
        elif target_tier == "hd":
            hd_selected = hd_current | {pet_id}
            uhd_selected = uhd_current - {pet_id}
        else:
            hd_selected = hd_current - {pet_id}
            uhd_selected = uhd_current - {pet_id}
        if hd_selected != hd_current or uhd_selected != uhd_current:
            updated = replace(
                self._settings, hd_pack_pets=hd_selected, uhd_pack_pets=uhd_selected
            )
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

    def _release_pack_variant(self, pet_id: str, tier: str) -> bool:
        if tier == "hd":
            self.hd_packs.cancel_download(pet_id)
        if self.pet_store.task_for(pet_id).tier == tier:
            self.pet_store.cancel_download(pet_id)
        candidates = self._fallback_order_without(pet_id, tier)
        fallback = next(iter(candidates), None)
        if self.catalog.pet_id == pet_id and self.catalog.pack_tier == tier:
            for candidate in candidates:
                try:
                    self._set_pack_tier(pet_id, candidate)
                except (OSError, RuntimeError, ValueError) as error:
                    self.logger.warning("Could not activate %s pack for %s: %s", candidate, pet_id, error)
                    continue
                if self.catalog.pack_tier == candidate:
                    fallback = candidate
                    break
            if self.catalog.pet_id == pet_id and self.catalog.pack_tier == tier:
                if pet_id == DEFAULT_PET_ID:
                    return False
                self._switch_pet(DEFAULT_PET_ID)
        if tier == "uhd" and pet_id in self._settings.uhd_pack_pets:
            self._save_tier_preference(pet_id, "hd" if fallback == "hd" else "standard")
        elif tier == "hd" and pet_id in self._settings.hd_pack_pets:
            self._save_tier_preference(pet_id, "uhd" if fallback == "uhd" else "standard")
        return True

    def _release_hd_pack(self, pet_id: str) -> bool:
        return self._release_pack_variant(pet_id, "hd")

    def _remove_hd_pack(self, pet_id: str) -> None:
        if self.storage_migration.is_busy:
            return
        if is_valid_pet_id(pet_id) and self._release_hd_pack(pet_id):
            self.hd_packs.remove_pack(pet_id)
            self._refresh_pets(notify=False, changed_pet=pet_id)

    def _remove_store_variant(self, pet_id: str, tier: str) -> None:
        if self.storage_migration.is_busy or not is_valid_pet_id(pet_id) or tier not in {"standard", "hd", "uhd"}:
            return
        if tier in {"hd", "uhd"}:
            if not self._release_pack_variant(pet_id, tier):
                return
        elif not (self._bundled_pet_directory(pet_id) / _MANIFEST_NAME).is_file():
            if not self._release_pack_variant(pet_id, "standard"):
                return
        self.pet_store.remove_variant(pet_id, tier)
        self._refresh_pets(notify=False, changed_pet=pet_id)

    def _remove_store_pet(self, pet_id: str) -> None:
        if self.storage_migration.is_busy or not is_valid_pet_id(pet_id) or self._bundled_pet_directory(pet_id).exists():
            return
        self.hd_packs.cancel_download(pet_id)
        if self.catalog.pet_id == pet_id:
            self._switch_pet(DEFAULT_PET_ID)
        self._save_tier_preference(pet_id, "standard")
        self.pet_store.remove_pet(pet_id)
        for entry in self.addon_packs.entries_for_pet(pet_id):
            if self.addon_packs.is_installed(pet_id, entry.addon_id):
                self.addon_packs.remove_pack(pet_id, entry.addon_id)
        self._refresh_pets(notify=False, changed_pet=pet_id)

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
        if self._shut_down:
            raise RuntimeError("应用正在退出，已中止安装。")
        previous = self._settings
        previous_deferred = self._deferred_pet_id
        is_update = controller.task_for(pet_id).is_update
        tier_change = (pet_id, tier) if tier in {"hd", "uhd"} and not is_update else None
        try:
            self._refresh_pets(notify=False, tier_change=tier_change, validate_all=False,
                               changed_pet=pet_id, installed_pack=transaction.directory.resolve())
            transaction.commit()
        except Exception:
            self.logger.exception("Could not activate newly installed %s pack for %s", tier, pet_id)
            release = PackFileChange(transaction.directory.resolve())
            self._release_pack_media(release)
            try:
                release.wait_for_release()
                transaction.rollback()
            finally:
                release.rolled_back = True
                release.finished.set()
                self._pack_changes.discard(release)
            settings_changed = self._settings != previous
            self._settings = previous
            self._deferred_pet_id = previous_deferred
            try:
                self._refresh_pets(notify=False, validate_all=False, changed_pet=pet_id,
                                   force_settings_save=settings_changed)
            except Exception:
                self.logger.exception("Could not reload %s after rolling back its pack", pet_id)
                self._pack_changes.difference_update(
                    change for change in tuple(self._pack_changes)
                    if change.directory == release.directory and change.finished.is_set()
                )
                self._sync_form_music()
                self._sync_animation_timer_pacing()
            raise
        if self._settings != previous:
            self.tuning.settingsChanged.emit()
        self.ui.refresh(force=True)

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
        del pack_id
        if self._shut_down:
            return
        finished = {
            change
            for change in self._pack_changes
            if change.finished.is_set()
            and change.directory.parent.resolve() == self.music_packs.music_packs_root.resolve()
        }
        self._pack_changes.difference_update(finished)
        self.music.set_builtin_tracks(load_available_music_library(self.music_packs.music_packs_root))
        self.ui.refresh(force=True)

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
            if pet_id == self._settings.pet_id and self._pack_media_blocked(self.catalog.manifest_path):
                finished = {change for change in self._pack_changes if change.finished.is_set() and change.directory.name == pet_id}
                self._pack_changes.difference_update(finished)
                self._pause_failed_playback(AtlasFrameError(tier, ValueError(message)))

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

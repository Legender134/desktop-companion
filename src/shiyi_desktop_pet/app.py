"""Executable composition root for the standalone Shiyi desktop pet."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, replace
from functools import partial
import logging
import os
from pathlib import Path
from random import Random
import subprocess
import sys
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
from .async_preloader import AsyncAtlasPreloader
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
from .hd_pack_service import HdPackController, PackFileAccess, PackFileChange
from .keyboard_hook import LowLevelKeyboardHook
from .menu_controller import MenuCommand, MenuController
from .multiform import MultiformController, RuntimeCommand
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
from .settings import AppSettings, PetOverrides, SettingsStore, VALID_FORM_SWITCH_MODES, VALID_UI_THEMES
from .single_instance import SingleInstanceGuard
from .speech_bubble import SpeechBubbleWindow
from .startup import StartupManager
from .tray_controller import TrayController
from .tuning_controller import AppSettingsController
from .tuning_catalog import form_weight_defaults, scripted_weight_override
from .ui.coordinator import CompanionUIManager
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
        hd_root = (
            hd_pack_controller.hd_root
            if hd_pack_controller is not None
            else (getattr(pet_registry, "hd_root", None)
                  or getattr(pet_store_controller, "hd_root", None) or roaming_data_dir / "hd-packs")
        )
        user_pets_root = (
            getattr(pet_registry, "user_root", None)
            or getattr(pet_store_controller, "user_pets_root", None) or roaming_data_dir / "pets"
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
            self.window = PetWindow(self.catalog, use_window_mask=False)
        else:
            self.window = window_factory(self.catalog)
        self._preloader = AsyncAtlasPreloader(parent=self.window)
        self._pending_playback: PlaybackOwner | None = None
        self._preloader.preloadFinished.connect(self._on_preload_finished)
        self._audio_player = audio_player or ActionAudioPlayer(
            self.window,
            enabled=self._settings.sound_enabled,
            logger=self.logger,
        )
        self._sounding_action: ActionKey | None = None
        self.voice = VoiceController(
            self.window, player=voice_player,
            bubble_factory=lambda: SpeechBubbleWindow(self.window, mode=self._settings.ui_theme),
            start_speaking=lambda action, token: self._playback.start_speaking(self, action, token),
            stop_speaking=lambda token: self._playback.stop_speaking(self, token),
            now_ms=lambda: self._now_ms(),
        )
        self.voice.configure(self._settings)
        self._voice_files = PackFileAccess(self.window)
        self._pack_changes: set[PackFileChange] = set()
        self._voice_files.releaseRequested.connect(self._release_pack_media)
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
            sequence_items_supplier=lambda: self.catalog.sequences,
            effects_quality_available_supplier=lambda: self.catalog.has_optional_effects,
            sound_available_supplier=lambda: self.catalog.has_audio,
            voice_available_supplier=lambda: self.catalog.has_voice,
            base_size_supplier=lambda: self.catalog.base_body_size(self._current_form()),
        )
        self._body_menu = None
        self.tuning = AppSettingsController(self)
        self.tuning.petOverridesChanged.connect(self._on_pet_runtime_overrides_changed)
        local_data_dir = _default_data_root("LOCALAPPDATA") / SETTINGS_DIRECTORY
        if getattr(sys, "frozen", False) or (
            isinstance(settings_store, SettingsStore) and settings_store.path == roaming_data_dir / "settings.ini"
        ):
            cleanup_update_artifacts(
                local_data_dir / "updates", hd_packs_dir=hd_root, user_pets_dir=user_pets_root,
            )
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
            log_path=local_data_dir / LOG_FILENAME,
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
            preview_cache_dir=local_data_dir / "cache" / "store-previews",
            logger=self.logger,
            parent=self.window,
        )
        self.pet_store.bind_hd_controller(self.hd_packs)
        self.wallpapers = WallpaperDownloadController(
            server_url=server_url,
            logger=self.logger,
            parent=self.window,
        )
        self.wallpapers.completed.connect(self._on_wallpaper_completed)
        self.hd_packs.file_access = self._voice_files
        self.pet_store.file_access = self._voice_files
        self._auto_check_updates = (
            QGuiApplication.platformName() != "offscreen"
            if auto_check_updates is None
            else bool(auto_check_updates)
        )
        self.updater.updateAvailable.connect(self._on_update_available)
        self.updater.deltaApplyStarted.connect(self.request_quit)
        self.hd_packs.packInstalled.connect(self._on_hd_pack_installed)
        self.pet_store.packInstalled.connect(self._on_store_pack_installed)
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
        self._audio_warmup.setInterval(16)
        self._audio_warmup.timeout.connect(self._preload_catalog_audio)
        self._pending_audio: Iterator[Path] = iter(())
        self._preview_warmup = QTimer(self.window)
        self._preview_warmup.setInterval(250)
        self._preview_warmup.timeout.connect(self._warm_next_preview)
        self._update_check_timer = QTimer(self.window)
        self._update_check_timer.setSingleShot(True)
        self._update_check_timer.setInterval(4000)
        self._update_check_timer.timeout.connect(self._run_auto_update_check)

        self.window.action_requested.connect(
            lambda action: self.trigger_action(action, from_single_click=self.window.dispatching_single_click)
        )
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
        self, pet_id: str, *, validate_all: bool = False, hd_enabled: frozenset[str] | None = None,
    ) -> tuple[PetRegistrySnapshot, PetDefinition | None, AnimationCatalog | None]:
        scan = getattr(self.pet_registry, "refresh_with_selected", None)
        if scan is None:
            snapshot, validated = self.pet_registry.refresh(), None
        elif isinstance(self.pet_registry, PetRegistry):
            snapshot, validated = scan((pet_id, DEFAULT_PET_ID), publish=False,
                                       validate_all=validate_all, hd_enabled=hd_enabled)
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

    def _save_settings(self, settings: AppSettings | None = None) -> None:
        if settings is None:
            settings = self._settings
        if self._deferred_pet_id is not None:
            settings = replace(settings, pet_id=self._deferred_pet_id)
        self.settings_store.save(settings)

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
            catalog.sequences,
            catalog.cooldown_groups,
            default_form=catalog.default_form,
            rng=self._rng,
            forms=tuple(form.key for form in catalog.forms),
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
            self._sounding_action = None
            self._audio_player.stop()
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
        if self.catalog.manifest_path.parent.resolve() == change.directory:
            self._audio_warmup.stop()
            self._pending_audio = iter(())
            self._audio_player.clear_cache()
            self.voice.release_media()

    def _pack_media_blocked(self, path: Path) -> bool:
        if not self._pack_changes:
            return False
        directory = path.parent.resolve()
        return any(change.directory == directory and change.blocks_playback for change in self._pack_changes)

    def _speak(
        self, *, clip_id: str | None = None, category: str | None = None,
        trigger: str | None = None, action: ActionKey | None = None, autoplay: bool = False,
    ) -> bool:
        pack = self.catalog.voice_pack
        if (
            pack is None or self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}
            or self._paused_idle_frame is not None
        ):
            return False
        if self._pack_media_blocked(pack.manifest_path):
            return False
        form = self._current_form()
        return self.voice.speak(
            pack, form_id=form, form_speaking_action=self.catalog.speaking_action_for(form),
            action_id=action if autoplay or trigger == "click" else (action or self.current_action), clip_id=clip_id,
            category=category, trigger=trigger, autoplay=autoplay,
        )

    def _download_wallpaper_command(self, command: MenuCommand) -> None:
        pet_id = str(command.value or self.catalog.pet_id)
        asset = wallpaper_for_pet(pet_id)
        if asset is None or self.wallpapers.busy:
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
            if not selected:
                return
            destination = Path(selected)
            if destination.suffix.lower() != ".png":
                destination = destination.with_suffix(".png")
        self.wallpapers.start_download(pet_id, destination)

    def _on_wallpaper_completed(self, pet_id: str, saved_path: str) -> None:
        if os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}:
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

    def _sync_voice_form(self, *, autoplay: bool = False, click_voice_token: int | None = None) -> None:
        if not self.catalog.has_voice:
            return
        form = self._current_form()
        if self._voice_form != form:
            self._voice_form = form
            if click_voice_token is not None and self.voice.continue_in_form(click_voice_token, form):
                return
            self.voice.release_media()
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
            not manual and not self._settings.auto_form_switch_enabled
        ):
            return False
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
        self._cancel_showcase()
        with self._recover_atlas_errors():
            self._execute_runtime_command(command)
            self._defer_autonomous()
            return True
        return False

    def trigger_sequence(
        self, key: str, manual: bool = True, *, switch_mode: str | None = None
    ) -> bool:
        if self._paused_idle_frame is not None or (
            not manual and not self._settings.auto_form_switch_enabled
        ):
            return False
        sequence = self.multiform.sequence(key)
        if not manual and self._autoplay_weight(sequence) == 0:
            return False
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
        self._cancel_showcase()
        with self._recover_atlas_errors():
            self._execute_runtime_command(command)
            self._defer_autonomous()
            return True
        return False

    def _request_form(self, form: str, action: ActionKey | None = None) -> None:
        if self._paused_idle_frame is not None:
            return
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

    def _play_form_request(self, command: RuntimeCommand | None, *, instant: bool) -> bool:
        if command is None:
            self.ui.runtime_changed()
            return False
        self._cancel_showcase()
        self._playback.fixed_look_degrees = None
        self._playback.live_gaze_active = False
        self._playback.last_cursor_position = QCursor.pos()
        self._playback.last_cursor_move_ms = self._now_ms()
        self.gaze_smoother.reset()
        self.behavior.request_gaze(None)
        self._defer_autonomous()
        if instant:
            self._finish_scripted_playback()
            self._audio_player.stop()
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
        playback = getattr(self, "_playback", None)
        if playback is not None:
            playback.clear_runtime_motion(self)
        self._runtime_repeat_remaining = 0
        self._runtime_step_hold_ms = 0
        self._runtime_hold_until_ms = None
        self.behavior.scripted_finished()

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
        self._on_timeline_action_started(self.timeline.action)
        if self.catalog.has_audio and self._settings.sound_enabled:
            self._pending_audio = iter(dict.fromkeys(self._catalog_audio_paths(self.catalog)))
            self._audio_warmup.start()
        if self._pet_snapshot.previews.has_pending:
            self._preview_warmup.start()
        self.animation_timer.start()
        self.gaze_timer.start()
        self._schedule_wander()
        self._schedule_autonomous()
        if self._auto_check_updates and self._settings.auto_update_check_enabled:
            self._update_check_timer.start()
        try:
            self.hook.start()
        except Exception as error:
            self.logger.exception("Keyboard hook startup failed")
            self._disable_hook_for_session(error)

    def _hide_for_shutdown(self, close_ui: Callable[[], None]) -> None:
        self._shut_down = True
        self.behavior.begin_shutdown()
        self.voice.release_media()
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
        self._audio_player.stop()
        self._presentation.release_render_buffers()

    def shutdown(self) -> None:
        if self._shutdown_complete:
            return
        self._shutdown_complete = True
        if self._shut_down:
            self.ui.shutdown()
        else:
            self._hide_for_shutdown(self.ui.shutdown)
        self._hard_cancel_runtime(show_cleanup=False)
        self._preloader.shutdown()
        self._playback.shutdown_speaking()
        self.updater.shutdown()
        self.feedback_client.shutdown()
        self.hd_packs.shutdown()
        self.pet_store.shutdown()
        try:
            self.hook.stop()
        except Exception:
            self.logger.exception("Could not stop keyboard hook")
        try:
            self._save_settings()
        except Exception:
            self.logger.exception("Could not save application settings")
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
                resolved = (
                    self._playback.choose_random_action(self, manual=manual)
                    if action is ActionId.RANDOM else self.catalog.resolve_action(action)
                )
                transition = None
                if resolved is not None:
                    transition = self._trigger_action(
                        resolved, manual=manual, target_form=target_form, interaction_voice=not from_single_click,
                    )
                if from_single_click and self.catalog.has_voice:
                    token = None
                    if self._settings.voice_on_click_enabled and self._speak(trigger="click", action=resolved):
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
        self._cancel_showcase()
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
        details = self.catalog.action_menu_details()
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
        self._cancel_showcase()
        command = self.multiform.request_restore(self._now_ms())
        if command is not None:
            with self._recover_atlas_errors():
                self._execute_runtime_command(command)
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
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                self._playback.start_showcase(self)

    def _cancel_showcase(self) -> None:
        self._playback.cancel_showcase()

    def begin_wander(self) -> None:
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                self._playback.begin_wander(self)

    def dispatch_menu(self, command: MenuCommand) -> None:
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
        if command.kind == "voice_volume" or (command.kind == "toggle" and command.target in _VOICE_TOGGLES):
            if command.kind == "voice_volume":
                volume = float(command.value)
                if not 0.0 <= volume <= 1.0:
                    raise ValueError("voice_volume must be between 0 and 1")
                updated = replace(self._settings, voice_volume=volume)
            else:
                updated = replace(self._settings, **{command.target: bool(command.value)})
            self._save_settings(updated)
            self._settings = updated
            self.voice.configure(updated)
            self.ui.refresh()
            return
        if command.kind in {
            "pet", "refresh_pets", "about", "ui_theme", "form", "form_switch_mode",
            "open_pets_directory", "hd_pack_mode", "hd_pack_remove",
            "store_remove_variant", "store_remove_pet", "store_dismiss_migration",
        } or (
            command.kind == "toggle"
            and command.target in {"menu_details_enabled", "startup_enabled", "auto_update_check_enabled"}
        ):
            try:
                self._dispatch_menu_command(command)
            finally:
                self.ui.refresh(force=command.target == "startup_enabled" or command.kind.startswith("store_"))
            return
        if command.kind != "effects_quality":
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
                if self.multiform.busy:
                    self._hard_cancel_runtime()
                self._cancel_showcase()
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
        if kind == "toggle":
            self._dispatch_toggle(command.target, bool(command.value))
            return
        if kind == "scale":
            self._settings = replace(self._settings, scale_percent=int(command.value))
            self._presentation.displayed_frame = None
            self._render_current_frame()
            self._recover_window_visibility()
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
        if kind == "hd_pack_mode":
            self._set_hd_pack_mode(str(command.target or ""), bool(command.value))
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
        if kind == "animation_speed":
            self._settings = replace(self._settings, animation_speed=str(command.value))
            return
        if kind == "effects_quality":
            value = str(command.value)
            if value not in {"full", "simplified"}:
                raise ValueError(f"unsupported effects quality: {value}")
            if value == self._settings.effects_quality:
                return
            self._settings = replace(self._settings, effects_quality=value)
            self._alpha_cache.clear()
            self._presentation.displayed_frame = None
            self._render_current_frame()
            self._save_settings()
            return
        if kind == "movement_speed":
            self._settings = replace(self._settings, movement_speed=str(command.value))
            return
        if kind == "wander_intensity":
            value = str(command.value)
            if value not in _WANDER_PROFILES:
                raise ValueError(f"unsupported wander intensity: {value}")
            self._settings = replace(self._settings, wander_intensity=value)
            return
        if kind == "gaze_mode":
            value = str(command.value)
            if value not in {"active", "always"}:
                raise ValueError(f"unsupported gaze mode: {value}")
            self._settings = replace(self._settings, gaze_mode=value)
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
        prepared = self._prepare_pet(definition)
        self._commit_pet(prepared, replace(self._settings, pet_id=pet_id))
        self._migrated_missing_pet_id = None
        self._pet_snapshot.previews.capture(pet_id, prepared.icon)
        self.ui.reanchor_popover()

    def _commit_pet(
        self, prepared: _PreparedPet, settings: AppSettings, *, snapshot: PetRegistrySnapshot | None = None,
        completed_changes: Collection[PackFileChange] = (),
    ) -> None:
        rng_state = self._rng.getstate()
        prepared_wavs = self._audio_player.prepare_wav_cache(
            self._catalog_audio_paths(prepared.catalog)
        )
        try:
            prepared.autoplay.reset(self._now_ms())
            presentation = self._stage_pet_window(prepared, settings, snapshot=snapshot)
        except BaseException:
            self._audio_player.discard_wav_cache(prepared_wavs)
            self._rng.setstate(rng_state)
            raise

        self.voice.release_media(reset_context=True)
        self._cancel_playback_preload()
        self._hard_cancel_runtime(show_cleanup=False)
        self.wander_timer.stop()
        self.autonomous_timer.stop()
        self._motion.reset()
        self._motion.manual_burst_start = None
        self._motion.manual_burst_target = None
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
        self._cancel_showcase()
        if self.behavior.current_action is not None:
            self.behavior.manual_finished()
        self._playback.last_random_action = None
        self._playback.last_random_group = None
        self._playback.last_action_played_ms.clear()
        self._audio_warmup.stop()
        self._pending_audio = iter(())
        self._audio_player.install_wav_cache(prepared_wavs)
        self._pack_changes.difference_update(completed_changes)
        self._playback.start(prepared.idle_action, self._now_ms())
        if was_paused and self._started:
            self.animation_timer.start()
            self.gaze_timer.start()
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

        try:
            undo.append(lambda: self.window.set_catalog(old_catalog))
            self.window.set_catalog(prepared.catalog)
            undo.append(restore_frame)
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
            store = self.settings_store
            scope = (store.using_pet_snapshot(snapshot)
                     if snapshot is not None and isinstance(store, SettingsStore) else nullcontext())
            with scope:
                store.save(settings)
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
        self, *, notify: bool, tier_change: tuple[str, bool] | None = None, validate_all: bool = True,
    ) -> None:
        # Only a catalog scanned after the swap may reopen media at the same paths.
        completed_changes = {change for change in self._pack_changes if change.finished.is_set()}
        requested_pet_id = self._deferred_pet_id or self._settings.pet_id
        settings = self._settings
        if tier_change is not None:
            pet_id, enable_hd = tier_change
            enabled = settings.hd_pack_pets
            settings = replace(settings, hd_pack_pets=enabled | {pet_id} if enable_hd else enabled - {pet_id})
        snapshot, selected, scanned_catalog = self._scan_pets(
            requested_pet_id, validate_all=validate_all, hd_enabled=settings.hd_pack_pets,
        )
        if self._scan_missed_pet(snapshot, requested_pet_id):
            if notify:
                message = (
                    "当前宠物资源暂时无法读取，继续使用当前宠物。"
                    if snapshot.scan_complete
                    else "无法扫描全部宠物目录，继续使用当前宠物。"
                )
                self.tray.show_message(PRODUCT_NAME, message)
            return
        if selected is None:
            if notify:
                self.tray.show_message(PRODUCT_NAME, "没有发现可用宠物，继续使用当前宠物。")
            return
        if tier_change is not None:
            target = snapshot.by_id(pet_id)
            if target is None or target.is_hd_pack != enable_hd:
                raise ValueError("无法载入所选资源版本。")
        settings = replace(settings, pet_id=selected.pet_id, pet_overrides=settings.validated_overrides(snapshot))
        prepared = self._prepare_pet(
            selected, catalog=scanned_catalog, overrides=settings.overrides_for(selected.pet_id)
        )
        self._commit_pet(prepared, settings, snapshot=snapshot, completed_changes=completed_changes)
        if snapshot.previews.get(selected.pet_id) is None:
            snapshot.previews.capture(selected.pet_id, prepared.icon)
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

    def _open_user_pet_directory(self) -> None:
        root = self.pet_registry.user_root
        if root is None:
            self.tray.show_message(PRODUCT_NAME, "当前版本没有可写的用户宠物目录。")
            return
        root.mkdir(parents=True, exist_ok=True)
        if self._open_pet_directory(root) is False:
            self.tray.show_message(PRODUCT_NAME, "无法打开宠物目录。")

    def center_on_cursor_screen(self) -> None:
        try:
            area = self._screens.area_at(QCursor.pos())
        except RuntimeError:
            return
        self._move_window(center_position(area, self._pet_size()))
        self.ui.reanchor_popover()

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
        if target in {"menu_details_enabled", "auto_update_check_enabled"}:
            self._settings = updated
            return
        self._settings = updated
        if target == "wander_enabled":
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
            if not enabled:
                self._sounding_action = None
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
        self._render_current_frame()
        self._schedule_autonomous()

    def _digit_pressed(self, digit: int) -> None:
        if self.ui.focus_blocks_digits:
            return
        if digit not in KEY_TO_ACTION:
            raise ValueError(f"unsupported digit: {digit}")
        action = self.catalog.hotkey_action(digit)
        if action is not None:
            self.trigger_action(action)

    def _hook_failed(self, message: str) -> None:
        error = getattr(self.hook, "last_error", None) or message
        self.logger.error("Keyboard hook failed: %s", error)
        self._disable_hook_for_session(error)

    def _disable_hook_for_session(self, error: object) -> None:
        del error
        self._hook_available = False
        self._session_hover_digits_enabled = False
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
        self._cancel_playback_preload()
        self.voice.release_media()
        now_ms = self._now_ms()
        self.logger.warning("Cannot play pet %s, atlas %s: %s", self.catalog.pet_id, error.atlas_id, error)
        self.animation_timer.stop()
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
        self._audio_player.stop()
        self._presentation.displayed_frame = None
        self._show_frame(frame)
        self.tray.show_message(
            PRODUCT_NAME,
            f"无法读取「{self.catalog.display_name}」的图集 {error.atlas_id}。"
            "已暂停播放，修复后可重新扫描宠物。",
        )

    def _animation_tick(self) -> None:
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                self._playback.tick(self)
                self._sync_animation_timer_pacing()

    def _sync_animation_timer_pacing(self) -> None:
        if (
            not self.animation_timer.isActive() or self._paused_idle_frame is not None
            or self._pending_playback is not None
        ):
            return
        delay = self._playback.next_frame_delay_ms(self, self._now_ms())
        if self.animation_timer.interval() != delay:
            self.animation_timer.setInterval(delay)

    def _cancel_playback_preload(self) -> None:
        self._pending_playback = None
        self._preloader.cancel()

    def _start_when_ready(
        self, action: ActionKey, owner: PlaybackOwner, start: Callable[[], None],
        *, overlay: tuple[str, str] | None = None,
    ) -> None:
        """Reserve playback while the performed clip's starting row is decoding."""
        if self._shut_down or self._paused_idle_frame is not None:
            return
        if self._pending_playback is not None:
            self._cancel_playback_preload()
        quality = self._effects_quality()
        catalog = self.catalog
        if overlay is not None and catalog.needs_async_transition_preload(*overlay, quality):
            decode = partial(catalog.preload_transition_atlases, *overlay, quality)
        elif overlay is None and catalog.needs_async_preload(action, quality):
            decode = partial(catalog.preload_action_atlases, action, quality)
        else:
            start()
            return
        self._pending_playback = owner
        self._audio_player.stop()
        self._sounding_action = None
        self._preloader.request(decode, (catalog, start))

    def _on_preload_finished(
        self, generation: int, payload: object, error: object
    ) -> None:
        if (
            self._shut_down
            or self._paused_idle_frame is not None
            or self._pending_playback is None
            or generation != self._preloader.generation
        ):
            return
        if not isinstance(payload, tuple) or len(payload) != 2:
            return
        catalog, start = payload
        if catalog is not self.catalog:
            return
        self._pending_playback = None
        if isinstance(error, AtlasFrameError):
            self._pause_failed_playback(error)
            return
        if error is not None:
            self.logger.warning("Async atlas preload failed, retrying on playback: %s", error)
        if self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}:
            return
        with self._recover_atlas_errors():
            start()
            self._animation_tick()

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
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                self._playback.gaze_tick(self, QCursor.pos(), cursor_angle)

    def _render_base(self, now_ms: int) -> None:
        self._playback.render_base(self, now_ms)

    def _render_current_frame(self) -> None:
        if self._paused_idle_frame is not None:
            self._show_frame(self._paused_idle_frame)
        else:
            self._playback.render_current_frame(self)

    def _resume_base_mode(self) -> None:
        self._playback.resume_base(self)

    def _effects_quality(self) -> str:
        return getattr(self._settings, "effects_quality", "full")

    def _show_frame(self, frame: RenderedFrame) -> None:
        self._presentation.show_frame(frame, self._settings.scale_percent)
        self._refresh_hover_snapshot()
        self._schedule_row_lookahead(frame)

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
        next_row = self.catalog.next_unloaded_row_for_action(action, frame_index, quality)
        if next_row is None:
            return
        aid, row = next_row
        catalog = self.catalog
        self._preloader.request_lookahead(
            (id(catalog), aid, row),
            lambda: catalog.preload_row(aid, row),
        )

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
        was_speaking = self._playback.speaking_action is not None
        self.voice.release_media()
        if was_speaking:
            with self._recover_atlas_errors():
                self._render_current_frame()
        self._cancel_playback_preload()
        self._audio_player.stop()
        self._interrupt_wander(reschedule=False)
        self.autonomous_timer.stop()
        self._cancel_showcase()
        self._hard_cancel_runtime()
        if self.behavior.current_action is not None:
            self.behavior.manual_finished()
            self._playback.start(
                self.catalog.idle_action_for(self._current_form()), self._now_ms()
            )
        self._motion.manual_burst_start = None
        self._motion.manual_burst_target = None
        self.behavior.begin_drag()

    def _drag_to(self, target: QPoint) -> None:
        self.window.move_pet(QPointF(target))
        self._refresh_hover_snapshot()

    def _finish_drag(self, target: QPoint) -> None:
        self.window.move_pet(QPointF(target))
        area = self._current_screen_area()
        clamped = clamp_position(
            self._pet_position(),
            self._pet_size(),
            area,
        )
        self._move_window(clamped)
        self.behavior.end_drag()
        self._schedule_wander()
        self._defer_autonomous()
        self._schedule_autonomous()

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
        self._interrupt_wander(reschedule=False)
        QTimer.singleShot(0, self._recover_window_visibility)

    def _connect_screen(self, screen: object) -> None:
        screen.availableGeometryChanged.connect(self._recover_window_visibility)

    def _recover_window_visibility(self, *args: object) -> None:
        del args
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
        self._schedule_wander()

    def _move_window(self, position: Point) -> None:
        self.window.move_pet(QPointF(position.x, position.y))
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

    def _warm_next_preview(self) -> None:
        if self._shut_down:
            return
        previews = self._pet_snapshot.previews
        previews.warm_next()
        if not previews.has_pending:
            self._preview_warmup.stop()
        self.ui.refresh(force=True)

    @staticmethod
    def _catalog_audio_paths(catalog: AnimationCatalog) -> Iterator[Path]:
        for action_id in catalog.action_ids:
            definition = catalog.definition(action_id)
            if definition.audio_path is not None:
                yield definition.audio_path

    def _on_timeline_action_started(self, action: ActionKey) -> None:
        if hasattr(self, "ui"):
            self.ui.runtime_changed()
        if not self._started or self._shut_down or self._paused_idle_frame is not None:
            return
        overrides = self._settings.overrides_for(self.catalog.pet_id)
        definition = self.catalog.definition(action) if action in self.catalog.action_ids else None
        try:
            if (
                definition is not None
                and definition.audio_path is not None
                and self._settings.sound_enabled
                and action not in overrides.muted_actions
                and not self._pack_media_blocked(definition.audio_path)
            ):
                self._sounding_action = action
                self._audio_player.play(
                    definition.audio_path,
                    volume=definition.audio_volume,
                    loop=definition.audio_loop,
                )
            else:
                self._sounding_action = None
                self._audio_player.stop()
        except Exception:
            self.logger.exception("Could not update audio for action %s", action)

    def _effective_action_weight(self, action: ActionKey, default_weight: int) -> int:
        return self._settings.overrides_for(self.catalog.pet_id).action_weights.get(
            action, default_weight
        )

    def _set_hd_pack_mode(self, pet_id: str, enable_hd: bool) -> None:
        if not is_valid_pet_id(pet_id):
            raise ValueError("invalid pet_id")
        if enable_hd and not self._has_hd_pack(pet_id):
            raise ValueError("尚未下载该灵伴的高清资源包。")
        if not enable_hd and not self._has_standard_pack(pet_id):
            return
        self._refresh_pets(notify=False, tier_change=(pet_id, enable_hd))

    def _save_hd_preference(self, pet_id: str, enable_hd: bool) -> None:
        current = self._settings.hd_pack_pets
        selected = current | {pet_id} if enable_hd else current - {pet_id}
        if selected != current:
            updated = replace(self._settings, hd_pack_pets=selected)
            self._save_settings(updated)
            self._settings = updated

    def _bundled_pet_directory(self, pet_id: str) -> Path:
        return getattr(self.pet_registry, "bundled_root", resource_root() / "pets") / pet_id

    def _has_standard_pack(self, pet_id: str) -> bool:
        return ((self._bundled_pet_directory(pet_id) / _MANIFEST_NAME).is_file()
                or self.pet_store.is_standard_installed(pet_id))

    def _has_hd_pack(self, pet_id: str) -> bool:
        return self.pet_store.is_hd_installed(pet_id) or self.hd_packs.is_installed(pet_id)

    def _release_hd_pack(self, pet_id: str) -> bool:
        self.hd_packs.cancel_download(pet_id)
        self.pet_store.cancel_download(pet_id)
        if self.catalog.pet_id == pet_id:
            has_standard = self._has_standard_pack(pet_id)
            if has_standard and self.catalog.is_hd_pack:
                self._set_hd_pack_mode(pet_id, False)
            if self.catalog.pet_id == pet_id and (not has_standard or self.catalog.is_hd_pack):
                if pet_id == DEFAULT_PET_ID:
                    return False
                self._switch_pet(DEFAULT_PET_ID)
        self._save_hd_preference(pet_id, False)
        return True

    def _remove_hd_pack(self, pet_id: str) -> None:
        if is_valid_pet_id(pet_id) and self._release_hd_pack(pet_id):
            self.hd_packs.remove_pack(pet_id)
            self._refresh_pets(notify=False)

    def _remove_store_variant(self, pet_id: str, tier: str) -> None:
        if not is_valid_pet_id(pet_id) or tier not in {"standard", "hd"}:
            return
        if tier == "hd":
            if not self._release_hd_pack(pet_id):
                return
        elif self.catalog.pet_id == pet_id and not self._bundled_pet_directory(pet_id).is_dir():
            if self._has_hd_pack(pet_id):
                self._set_hd_pack_mode(pet_id, True)
            if self.catalog.pet_id == pet_id and not self.catalog.is_hd_pack:
                self._switch_pet(DEFAULT_PET_ID)
        self.pet_store.remove_variant(pet_id, tier)
        self._refresh_pets(notify=False)

    def _remove_store_pet(self, pet_id: str) -> None:
        if not is_valid_pet_id(pet_id) or self._bundled_pet_directory(pet_id).exists():
            return
        self.hd_packs.cancel_download(pet_id)
        if self.catalog.pet_id == pet_id:
            self._switch_pet(DEFAULT_PET_ID)
        self._save_hd_preference(pet_id, False)
        self.pet_store.remove_pet(pet_id)
        self._refresh_pets(notify=False)

    def _on_store_pack_installed(self, pet_id: str, tier: str) -> None:
        self._reload_installed_pack(pet_id, tier, is_update=self.pet_store.task_for(pet_id).is_update)

    def _on_hd_pack_installed(self, pet_id: str) -> None:
        self._reload_installed_pack(pet_id, "hd", is_update=self.hd_packs.task_for(pet_id).is_update)

    def _reload_installed_pack(self, pet_id: str, tier: str, *, is_update: bool) -> None:
        if self._shut_down:
            return
        previous = self._settings
        try:
            # First HD installs activate the new tier. Updates reload the selected tier in place.
            tier_change = (pet_id, True) if tier == "hd" and not is_update else None
            self._refresh_pets(notify=False, tier_change=tier_change, validate_all=False)
            if self._migrated_missing_pet_id == pet_id:
                self._migrated_missing_pet_id = None
        except (OSError, ValueError):
            self.logger.exception("Could not refresh newly installed %s pack for %s", tier, pet_id)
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

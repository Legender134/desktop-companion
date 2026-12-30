"""Runtime, input and playback state owned by one desktop pet."""

from __future__ import annotations

from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager, nullcontext
import ctypes
from dataclasses import InitVar, dataclass, field, replace
from functools import partial
from itertools import islice
from math import ceil
import os
from pathlib import Path
from random import Random
import sys
from time import monotonic
from typing import TYPE_CHECKING, Literal
from weakref import finalize

from PySide6.QtCore import QObject, QPoint, QPointF, QSignalBlocker, QTimer, Qt, Signal
from PySide6.QtGui import QImage
from PySide6.QtWidgets import QFileDialog, QMessageBox

from ._animation_atlas import AtlasFrameError
from .animation_catalog import AnimationCatalog
from .animation_player import AnimationTimeline
from .async_preloader import (
    AsyncAtlasPreloader, DecodeBudgetBusy, OpeningBudgetExceeded, PreloadCancelled, SurfaceCache,
    _surface_entry_bytes, surface_sizes, window_mask_image,
)
from .audio_arbitration import MusicOwner
from .audio_player import ActionAudioPlayer
from .autoplay import AutoplayBucketScheduler, AutoplayCandidate, AutoplayDefinition
from .behavior import BehaviorEngine, BehaviorMode
from .constants import KEY_TO_ACTION
from .geometry import Point, Rect, Size, clamp_position
from .hd_pack_service import PackFileChange
from .hit_zones import BodyHit, HitZoneResolver
from .instance_pack_reload import ReloadTarget
from .menu_controller import MenuCommand, MenuController
from .multiform import MultiformController, RuntimeCommand
from .models import (
    ActionId,
    ActionKey,
    ActionRole,
    PetActionDefinition,
    PetTransformationDefinition,
    RenderedFrame,
    is_manual_only_action,
)
from .pet_presentation import (
    BodyAlphaCache,
    HoverSnapshot,
    PetPresentation,
    center_position,
    rect_from_qrect,
    restore_window_position,
)
from .pet_registry import PetDefinition, PetRegistry
from .pet_window import PetWindow
from .playback_coordinator import (
    PlaybackCoordinator,
    PlaybackOwner,
    _WANDER_PROFILES,
)
from .product import APP_IDENTIFIER, PRODUCT_NAME, PRODUCT_VERSION
from .render_resources import DecodeBudgetExceeded, DecodeSession, PackRevision
from .settings import (
    AppSettings, InstanceSettings, PetOverrides, VALID_FORM_MUSIC_MODES, VALID_FORM_SWITCH_MODES,
    clamp_scale_percent,
)
from .speech_bubble import SpeechBubbleWindow
from .tuning_catalog import form_weight_defaults, scripted_weight_override
from .voice_controller import VoiceController
from .wander import WanderPlanner
from .wander_motion import WanderMotion

if TYPE_CHECKING:
    from .app import DesktopPetApplication


_VOICE_TOGGLES = {"voice_enabled", "voice_subtitles_enabled", "voice_autoplay_enabled", "voice_on_click_enabled"}
_UHD_WIDE_BUFFER_MS = 700
# Include the current sample. Keep about 120 ms ahead in 60 fps one-shot
# effects without growing the queue for slow playback, previews or loops.
_WIDE_VIDEO_SAMPLES = {"normal": 8, "fast": 11}


@dataclass(frozen=True, slots=True, weakref_slot=True)
class _PreparedIdleSurfaces:
    scale: int
    dpr: float
    quality: str
    entries: tuple[tuple[object, RenderedFrame, QImage, QImage | None], ...]
    cache: InitVar[SurfaceCache]
    reservation: InitVar[object]
    release_reservation: finalize = field(init=False, repr=False, compare=False)

    def __post_init__(self, cache: SurfaceCache, reservation: object) -> None:
        object.__setattr__(self, "release_reservation", finalize(self, cache.retire_owner, reservation))


@dataclass(frozen=True, slots=True)
class _PreparedPetMedia:
    catalog: AnimationCatalog
    form: str
    idle_action: ActionKey
    idle_frame: RenderedFrame
    icon: QImage
    revision: PackRevision
    idle_surfaces: _PreparedIdleSurfaces | None


@dataclass(frozen=True, slots=True)
class _PreparedPet(_PreparedPetMedia):
    multiform: MultiformController
    autoplay: AutoplayBucketScheduler


def _dcomp_enabled() -> bool:
    if sys.platform != "win32":
        return False
    override = os.getenv("DESKTOP_COMPANION_DCOMP", "").strip().lower()
    if override in {"0", "false", "no", "off"}:
        return False
    if override in {"1", "true", "yes", "on"}:
        return True
    try:
        return not bool(ctypes.WinDLL("user32").GetSystemMetrics(0x1000))  # SM_REMOTESESSION
    except OSError:
        return True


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
    instance_id: str = "main"
    pack_revision: PackRevision | None = None
    generation: int = 0
    form: str = ""
    wide: bool = False
    grouped: bool = False
    video_opening: bool = False
    native_opening: list[RenderedFrame] = field(default_factory=list, compare=False, repr=False)


@dataclass(frozen=True, slots=True)
class _DprRefresh:
    token: int
    key: tuple[object, int, int, bool]
    revision: PackRevision | None
    previous: RenderedFrame
    generation: int
    epoch: int
    canonical: tuple[ActionKey, int, str] | None = None


class PetInstance(QObject):
    """Own one top-level window and the playback state that drives it."""

    contextCommitted = Signal(str, str, str, int)

    def __init__(self, host: DesktopPetApplication, instance_id: str, requested_pet_id: str, rng: Random,
                 *, placement: InstanceSettings | None = None):
        super().__init__(host._host_root)
        self.host = host
        self.instance_id = instance_id
        self.requested_pet_id = requested_pet_id
        self.deferred_pet_id: str | None = None
        self.migrated_missing_pet_id: str | None = None
        self._opening_placement = placement
        self._restoring_form = False
        self._handling_click_action = False
        self.generation = 0
        self._selection_token = 0
        self.committed_context: tuple[str, str, int] | None = None
        self._failed_reload_context: tuple[str, str, int] | None = None
        self._closing = False
        self._close_done: set[str] = set()
        self._started = False
        self._rng = rng
        self.pack_revision: PackRevision | None = None
        self.always_on_top = host._settings.always_on_top
        self._applying_pin = False
        self.apply_placement(placement or host._settings)

    def apply_placement(self, settings: InstanceSettings | AppSettings) -> None:
        self.scale_percent = settings.scale_percent
        self.screen_name = settings.screen_name
        self.relative_x = settings.relative_x
        self.relative_y = settings.relative_y

    @property
    def pet_id(self) -> str:
        return self.definition.pet_id

    @property
    def pet_definition(self) -> PetDefinition:
        return self.definition

    @property
    def stable_form_id(self) -> str:
        return self.multiform.current_form

    @property
    def rng(self) -> Random:
        return self._rng

    @property
    def playback(self) -> PlaybackCoordinator:
        return self._playback

    @property
    def presentation(self) -> PetPresentation:
        return self._presentation

    @property
    def motion(self) -> WanderMotion:
        return self._motion

    @property
    def is_closing(self) -> bool:
        return self._closing

    def bump_generation(self) -> int:
        self.host.ai_conversation.invalidate_instance(self.instance_id)
        self.generation += 1
        if (wallpaper_sync := getattr(self.host, "wallpaper_sync", None)) is not None:
            wallpaper_sync.on_generation_changed(self.instance_id, self.generation)
        if hasattr(self.host, "_snapshot_timer") and self.host.instance_router.get(self.instance_id) is self:
            self.host._publish_input_snapshot()
        return self.generation

    def publish_committed_context(self) -> None:
        if (self._shut_down or self.window.current_frame is None
                or self.host.instance_router.get(self.instance_id) is not self
                or not self.host.render_resources.is_valid(self.pack_revision)):
            return
        if not self.window.frame_presented:
            # A reload stages its idle before swapping runtimes. It can still be
            # waiting for Qt to draw, including after a failed playback restart.
            self._after_frame_presented(self.publish_committed_context)
            self.window.flush_opening_pose()
            return
        context = (self.pet_id, self.stable_form_id, self.generation)
        self._wallpaper_form = self.stable_form_id
        self._failed_reload_context = None
        if context != self.committed_context:
            self.committed_context = context
            self.contextCommitted.emit(self.instance_id, *context)

    def _after_frame_presented(self, callback: Callable[[], None]) -> None:
        token, generation = self._playback_token, self.generation
        expected_frame, form = self.window.current_frame, self.stable_form_id

        def presented() -> None:
            current = self.window.current_frame
            # Same-tick WebP recovery can replace a GPU-only pose with its pixels.
            same_pose = current is expected_frame or (
                expected_frame is not None and expected_frame.image.isNull()
                and current is not None and current.identity == expected_frame.identity
            )
            if (token == self._playback_token and not self.is_stale(generation)
                    and form == self.stable_form_id and same_pose):
                callback()

        self.window.after_frame_presented(presented)

    def is_stale(self, generation: int) -> bool:
        return self._closing or generation != self.generation

    @property
    def _shut_down(self) -> bool:
        return self._closing or self.host._shut_down

    @property
    def _settings(self) -> AppSettings:
        return self.host._settings

    @property
    def settings(self) -> AppSettings:
        return self.placement_settings(self.host.settings)

    def placement_settings(self, settings: AppSettings) -> AppSettings:
        return replace(settings, pet_id=self.pet_id, scale_percent=self.scale_percent, always_on_top=self.always_on_top,
                       screen_name=self.screen_name, relative_x=self.relative_x, relative_y=self.relative_y)

    @property
    def ui(self):
        return self.host.ui

    @property
    def music(self):
        return self.host.music

    def _now_ms(self) -> int:
        return self.host._now_ms()

    def _motion_time_ms(self) -> float:
        # The host imports PetInstance and may already be patched before construction.
        # Check the defining code, not the value of a second clock sample.
        host_now = getattr(type(self.host), "_now_ms", None)
        code = getattr(host_now, "__code__", None)
        if ("_now_ms" in vars(self) or "_now_ms" in vars(self.host)
                or type(self)._now_ms is not _DEFAULT_PET_NOW_MS
                or getattr(host_now, "__module__", None) != f"{__package__}.app"
                or getattr(code, "co_qualname", None) != "DesktopPetApplication._now_ms"):
            return float(self._now_ms())
        return self.host._clock.nsecsElapsed() / 1_000_000

    def bind(
        self, definition: PetDefinition, prepared: _PreparedPet, window_factory: Callable[[AnimationCatalog], PetWindow], *,
        qa_window: bool = False, audio_player: ActionAudioPlayer | None = None,
    ) -> None:
        self.definition = definition
        self.catalog = prepared.catalog
        self.pack_revision = prepared.revision
        self._pet_icon = prepared.icon
        self._preview_scale_percent: int | None = None
        self._preview_scale_anchor: QPoint | None = None
        self._preview_body_rect = None
        self._playback = PlaybackCoordinator(
            BehaviorEngine(wander_enabled=self._settings.wander_enabled),
            AnimationTimeline(on_start=self._on_timeline_action_started),
        )
        self.behavior = self._playback.behavior
        self.timeline = self._playback.timeline
        self._motion = WanderMotion(WanderPlanner(self._rng))
        self.wander_planner = self._motion.planner
        self.gaze_smoother = self._playback.gaze_smoother
        self._render_session = self.host.render_resources.open_session(self.instance_id, prepared.revision)
        if window_factory is PetWindow:
            self.window = PetWindow(
                self.catalog, instance_id=self.instance_id, decode_session=self._render_session,
                use_window_mask=sys.platform != "win32",
                enable_dcomp=_dcomp_enabled(),
                video_decode_mode=self._settings.video_decode_mode,
            )
        else:
            self.window = window_factory(self.catalog)
            self.window.set_render_session(self._render_session)
            if self._settings.video_decode_mode != "auto":
                self.window.set_video_decode_mode(self._settings.video_decode_mode)
        try:
            self.window.instance_id = self.instance_id
            self.window.body_hit_context = lambda: (self.generation, self.stable_form_id)
            self.window.media_blocked_supplier = lambda: self.host._pack_media_blocked(self.catalog.manifest_path)
            self.window.atlas_error_handler = self._pause_failed_playback
        except AttributeError:
            pass
        self._preloader = AsyncAtlasPreloader(
            parent=self, surface_cache=self.window._surface_cache,
            prepare_window_mask=self.window.uses_window_mask,
            decode_session=self._render_session,
        )
        if (warmed := prepared.idle_surfaces) is not None:
            idle = prepared.idle_action
            tag = (prepared.multiform.current_form, warmed.quality, idle)
            cap = self._cap_to_native(idle)
            resident = self.catalog.prefers_resident_surfaces(
                idle, warmed.scale, warmed.dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap,
            )
            warmed.release_reservation()
            for key, frame, surface, mask in warmed.entries:
                if cap and surface_sizes(frame, warmed.scale, warmed.dpr, cap_to_native=True)[2:] != (
                    surface.width(), surface.height()
                ):
                    continue
                self._preloader.surface_cache.put(
                    key, warmed.scale, warmed.dpr, surface, frame=frame,
                    mask=mask if self.window.uses_window_mask else None,
                    resident=resident, priority=self.catalog.resident_priority(idle), tag=tag, cap_to_native=cap,
                )
        self._playback_token = 0
        self._timeline_serial = 0
        self._idle_standby_serial = -1
        self._preparing_pose_serial: int | None = None
        self._voice_form_serial = 0
        self._in_playback_tick = False
        self._pending_transaction: PlaybackTransaction | None = None
        self._pack_paused_opening: PlaybackTransaction | None = None
        self._pack_paused_timers: tuple[int, int] | None = None
        self._opening_runway: PlaybackTransaction | None = None
        self._wide_rows_ready = False
        self._outgoing_idle: tuple[ActionKey, int, int] | None = None
        self._opening_surface = None
        self._stream_request: tuple[object, int, int, bool] | None = None
        self._covered_request: tuple[object, int, int, bool] | None = None
        self._opening_native: RenderedFrame | None = None
        self._dpr_refresh: _DprRefresh | None = None
        self._dpr_timeout = QTimer(self)
        self._dpr_timeout.setSingleShot(True)
        self._dpr_timeout.setInterval(1500)
        self._dpr_timeout.timeout.connect(self._expire_dpr_refresh)
        self._dpr_rejected_strip: tuple[ActionKey, int, int, bool, str] | None = None
        self._visual_suspended = False
        self._hidden_deadlines: set[str] = set()
        self._active_strip_action: tuple[ActionKey, tuple[str, str] | None] | None = None
        self._wide_trim = QTimer(self)
        self._wide_trim.setSingleShot(True)
        self._wide_trim.setInterval(5000)
        self._wide_trim.timeout.connect(self._trim_spent_wide_streams)
        self._strip_coverage: tuple[object, ...] | None = None
        self._strip_plan = object()
        self._click_prefix: object | None = None
        self._wide_idle_plan = object()
        self._wide_demotions: dict | None = None
        self._refill_pending: tuple[object, ...] | None = None
        self._refill_denied: tuple[tuple[object, ...], int] | None = None
        self._strip_refill: Callable[[], None] | None = None
        self._strip_refill_posted = False
        self._strip_playhead: tuple[int, ActionKey, int] | None = None
        self._strip_occurrence: tuple[tuple[object, ...], int] | None = None
        self._fallback_presentation_count = 0
        self._last_resident_form: str | None = None
        self._walk_form = None
        self._walk_clips: list[ActionKey] = []
        self._walk_recheck = False
        self._walk_rows = []
        self._walk_due = 0.0
        self._preloader.preloadFinished.connect(self._on_preload_finished, Qt.ConnectionType.QueuedConnection)
        self._preloader.frameReady.connect(self._on_stream_frame_ready, Qt.ConnectionType.QueuedConnection)
        self._preloader.frameFailed.connect(self._on_stream_frame_failed, Qt.ConnectionType.QueuedConnection)
        self._audio_player = audio_player or ActionAudioPlayer(
            self.window,
            enabled=self._settings.sound_enabled,
            logger=self.host.logger,
        )
        self._sounding_action: ActionKey | None = None
        self._music_replaced_action: ActionKey | None = None
        self._sfx_handle = None
        self.voice = VoiceController(
            self.window, arbitrator=self.host.voice_arbitrator, instance_id=self.instance_id,
            generation=lambda: self.generation,
            bubble_factory=lambda: SpeechBubbleWindow(self.window, mode=self._settings.ui_theme),
            start_speaking=lambda action, token: self._playback.start_speaking(self, action, token),
            stop_speaking=lambda token: self._playback.stop_speaking(self, token),
            on_busy_changed=self._on_voice_busy_changed,
            now_ms=lambda: self._now_ms(),
        )
        self.voice.configure(self._settings)
        if qa_window:
            window_flags = self.window.windowFlags()
            window_flags &= ~Qt.WindowType.WindowType_Mask
            self.window.setWindowFlags(window_flags | Qt.WindowType.Window)
            self.window.setWindowTitle(f"{APP_IDENTIFIER} QA")
        self.window.setWindowFlag(
            Qt.WindowType.WindowStaysOnTopHint, self._settings.always_on_top
        )
        self._presentation = PetPresentation(self.window)
        self._restoring_form = bool(self._opening_placement and self._opening_placement.form_id
                                    and self._opening_placement.pet_id == definition.pet_id)
        self._opening_placement = None
        self._set_pet_playback(prepared)
        self._wallpaper_form = self.multiform.current_form
        self.form_autoplay.reset(self._now_ms())
        self._playback.last_cursor_position = self.host._cursor_position()
        self._playback.last_cursor_move_ms = self._now_ms()
        self._playback.start(prepared.idle_action, self._now_ms())
        self.menu_controller = MenuController(
            lambda: self.settings,
            self.host.startup_manager.is_enabled,
            lambda command: self.host.dispatch_menu(replace(command, instance_id=self.instance_id)),
            self.host.logger,
            pet_choices_supplier=lambda: self.host.pet_choices,
            action_items_supplier=self._action_menu_items,
            look_degrees_supplier=lambda: self.catalog.manual_look_degrees_for(self._current_form()),
            action_details_supplier=self._action_menu_details,
            gaze_frame_count_supplier=lambda: len(self.catalog.look_degrees_for(self._current_form())),
            shortcut_labels_supplier=self.effective_digit_shortcut_labels,
            transformation_items_supplier=lambda: self.catalog.transformations,
            effects_quality_available_supplier=lambda: self.catalog.has_optional_effects,
            sound_available_supplier=lambda: self.catalog.has_audio,
            voice_available_supplier=lambda: self.catalog.has_voice,
            base_size_supplier=lambda: self.catalog.base_body_size(self._current_form()),
        )
        self._body_menu = None
        self.animation_timer = self.host._frame_scheduler.timer(self)
        self._animation_deadline: int | None = None
        self._motion_deadline: int | None = None
        self._motion_only_tick = False
        self.animation_timer.setSingleShot(True)
        self.animation_timer.setInterval(16)
        self.animation_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self.animation_timer.timeout.connect(self._animation_tick)
        self.gaze_timer = QTimer(self)
        self.gaze_timer.setInterval(50)
        self.gaze_timer.timeout.connect(self._gaze_tick)
        self.wander_timer = QTimer(self)
        self.wander_timer.setSingleShot(True)
        self.wander_timer.timeout.connect(self._wander_timeout)
        self.autonomous_timer = QTimer(self)
        self.autonomous_timer.setSingleShot(True)
        self.autonomous_timer.timeout.connect(self._autonomous_timeout)
        self._audio_warmup = QTimer(self)
        self._audio_warmup.setSingleShot(True)
        self._audio_warmup.timeout.connect(self._preload_catalog_audio)
        self._pending_audio: Iterator[Path] = iter(())

    def connect_window(self) -> None:
        self._drag_timer = self.host._frame_scheduler.timer(self)
        self._drag_timer.timeout.connect(self._flush_drag_target)
        self._drag_target: QPoint | None = None
        self._preview_timer = self.host._frame_scheduler.timer(self)
        self._preview_timer.timeout.connect(self._flush_scale_preview)
        self._queued_scale: int | None = None
        self.window.action_requested.connect(self._window_action)
        self.window.body_clicked.connect(self.host.handle_body_click)
        self.window.click_preview_requested.connect(self._preview_body_click)
        self.window.click_preview_cancelled.connect(self._cancel_click_prefix)
        self.window.body_pressed.connect(self._on_body_pressed)
        self.window.body_released.connect(self._on_body_released)
        self.window.menu_requested.connect(self._open_popover)
        self.window.drag_started.connect(self._begin_drag)
        self.window.drag_moved.connect(self._drag_to)
        self.window.drag_finished.connect(self._finish_drag)
        self.window.drag_cancelled.connect(self._end_drag)
        self.window.input_geometry_changed.connect(self.host._window_input_changed)
        self.window.stacking_changed.connect(self.host._window_raised)
        self.window.close_requested.connect(self.host._close_pet_instance)
        self.window.device_pixel_ratio_changed.connect(self._on_device_pixel_ratio_changed)
        self.window.visual_visibility_changed.connect(self._on_visual_visibility_changed)
        self.window.video_frame_available.connect(self._on_video_frame_available)
        self.window.environment_changed.connect(self.host.wallpaper_sync.environment_changed)

    def _window_action(self, action) -> None:
        if not self.is_closing and not self.window.dispatching_body_click:
            if action is ActionId.JUMP:
                action = self.double_click_action()
            if action is not None:
                self.trigger_action(action, from_single_click=self.window.dispatching_single_click)

    def _preview_body_click(self, hit: BodyHit) -> None:
        """Read one likely candidate. Only the confirmed click owns RNG and cooldowns."""
        if (self._shut_down or not self._started or self._visual_suspended or not self.window.isVisible()
                or hit.instance_id != self.instance_id or self.is_stale(hit.generation)
                or hit.form_id != self.stable_form_id or self.host._pack_media_blocked(self.catalog.manifest_path)):
            return
        zones = self.catalog.hit_zones_for(hit.form_id) if hit.zone_eligible else ()
        zone = next((z for z in sorted(zones, key=lambda z: -z.priority) if z.contains(hit.nx, hit.ny)), None)
        choices = [
            (choice.action, choice.weight) for choice in zone.actions
            if hit.form_id in self.catalog.forms_for_action(choice.action)
            and not self.catalog.is_speaking_action(choice.action)
        ] if zone is not None else []
        if not choices:
            choices = self._playback.random_candidates(self, manual=True)
        if not choices:
            return
        if type(self._rng) is not Random:
            self._warm_click_prefix(max(choices, key=lambda item: item[1])[0])
            return
        # A double click, a cooldown change, or another draw can still supersede
        # this guess. The actual click always performs its own selection.
        preview = Random(0)
        preview.setstate(self._rng.getstate())
        ticket = preview.randrange(sum(weight for _, weight in choices))
        for action, weight in choices:
            if ticket < weight:
                self._warm_click_prefix(action)
                return
            ticket -= weight

    def handle_body_click(self, hit: BodyHit) -> None:
        if (self._shut_down or hit.instance_id != self.instance_id or self.is_stale(hit.generation)
                or hit.form_id != self.stable_form_id or self.host._pack_media_blocked(self.catalog.manifest_path)):
            return
        zones = self.catalog.hit_zones_for(hit.form_id) if hit.zone_eligible else ()
        result = self._hit_zone_resolver.resolve(hit, zones)
        if result.suppressed:
            return
        zone = result.zone
        if zone is None:
            self.trigger_action(ActionId.RANDOM, from_single_click=True)
            return
        choices = [
            choice for choice in zone.actions
            if hit.form_id in self.catalog.forms_for_action(choice.action)
            and not self.catalog.is_speaking_action(choice.action)
        ]
        action: ActionKey = ActionId.RANDOM
        if choices:
            ticket = self._rng.randrange(sum(choice.weight for choice in choices))
            for choice in choices:
                if ticket < choice.weight:
                    action = choice.action
                    break
                ticket -= choice.weight
        self.trigger_action(
            action, target_form=hit.form_id if choices else None,
            from_single_click=True, click_triggers=(zone.voice_trigger, "click"),
        )

    def _open_popover(self, point) -> None:
        self.host.instance_router.set_focused(self.instance_id)
        self.ui.open_popover(self.instance_id, point)

    def _run_close_steps(self, *steps: tuple[str, Callable[[], object]]) -> bool:
        first_error = None
        complete = True
        for name, action in steps:
            if name in self._close_done:
                continue
            self._close_done.add(name)
            try:
                if action() is False:
                    self._close_done.remove(name)
                    complete = False
            except Exception as error:
                self._close_done.remove(name)
                self.host.logger.exception("Could not close %s for %s", name, self.instance_id)
                first_error = first_error or error
        if first_error is not None:
            raise first_error
        return complete

    def _capture_close_position(self) -> None:
        try:
            if self.window.isVisible():
                if self._drag_target is not None:
                    self._place_drag_target(self._drag_target)
                self._drag_target = None
                self._save_window_position()
        except Exception:
            self.host.logger.exception("Could not capture window position")
        # Keep the last committed scale without decoding or repainting it.
        self._preview_scale_percent = self._preview_scale_anchor = self._preview_body_rect = None

    def begin_close(self) -> None:
        if not self._closing:
            self._closing = True
            self._closing_generation = self.generation
        self._pending_audio = iter(())
        self._run_close_steps(
            ("music", partial(self.music.release_instance, self.instance_id, self._closing_generation)),
            ("voice", self.voice.close),
            ("generation", self.bump_generation),
            ("window", self.window.begin_close),
            ("showcase", lambda: self._cancel_showcase() or None),
            ("behavior", self.behavior.begin_shutdown),
            ("preload", partial(self._cancel_playback_preload, resume_pacing=False)),
            ("position", self._capture_close_position),
            ("animation", self.animation_timer.stop),
            ("gaze", self.gaze_timer.stop),
            ("wander", self.wander_timer.stop),
            ("autonomous", self.autonomous_timer.stop),
            ("audio warmup", self._audio_warmup.stop),
            ("hide", self.window.hide),
            ("sound", self._stop_action_audio),
            ("buffers", self._presentation.release_render_buffers),
        )

    def release_pack_media(self, change: PackFileChange, *, suspend_rendering: bool = True) -> None:
        failure = None
        if isinstance(change.directory, Path):
            path_blocked = self.host._pack_audio_blocked
            try:
                self.host.sfx_arbitrator.release_pack_media(self._audio_player, change.directory, path_blocked)
            except Exception as error:
                failure = error
            try:
                self.voice.release_pack_media(change.directory, path_blocked)
            except Exception as error:
                failure = failure or error
        if suspend_rendering:
            self._suspend_pack_rendering()
        if failure is not None:
            raise failure

    def _suspend_pack_rendering(self) -> None:
        self.window.cancel_pending_click()
        self.window.release_video(retire_idle=True)
        if self._pack_paused_timers is None:
            self._pack_paused_timers = (self.wander_timer.remainingTime(), self.autonomous_timer.remainingTime())
        self.wander_timer.stop()
        self.autonomous_timer.stop()
        self.animation_timer.stop()
        self._animation_deadline = None
        if pending := self._pending_transaction:
            if pending.wide:
                self._playback.abort_pending_playback(self, pending.owner, settle=False)
            else:
                self._pack_paused_opening = pending
        self._pending_transaction = None
        self._playback_token += 1
        self._reset_strip_selection()
        # The host invalidates the revision and waits for every reader, including
        # readers from previously closed instances. Detach only cancels delivery.
        self._preloader.detach()
        self.window._clear_surface_cache()
        self.catalog.clear_frame_cache()
        self._audio_warmup.stop()
        self._pending_audio = iter(())

    def resume_pack_media(self, *, resume_rendering: bool = True) -> None:
        path_blocked = self.host._pack_audio_blocked
        try:
            self.voice.resume_pack_media(path_blocked)
        except Exception:
            self.host.logger.exception("Could not resume voice for %s", self.instance_id)
        try:
            self.host.sfx_arbitrator.resume_pack_media(self._audio_player, path_blocked)
        except Exception:
            self.host.logger.exception("Could not resume action audio for %s", self.instance_id)
        if resume_rendering:
            self._restore_render_session()
            self._motion.finish_manual_burst(self, snap=False)
            self._sync_form_music()
            paused, self._pack_paused_opening = self._pack_paused_opening, None
            if paused is not None and paused.catalog is self.catalog:
                with self._recover_atlas_errors():
                    self._start_when_ready(paused.action, paused.owner, paused.start, overlay=paused.overlay)
            self._sync_animation_timer_pacing()
            timers, self._pack_paused_timers = self._pack_paused_timers, None
            if timers is not None:
                for timer, remaining in zip((self.wander_timer, self.autonomous_timer), timers, strict=True):
                    if remaining >= 0 and self._started:
                        timer.start(remaining)
            self._restore_behavior_timers()

    def finish_close(self, *, deadline: float | None = None) -> bool:
        if deadline is None:
            deadline = monotonic() + 0.35
        return self._run_close_steps(
            # Cancellation returns whether there was a runtime to cancel.
            ("runtime", lambda: self._hard_cancel_runtime(show_cleanup=False) or None),
            ("preloader", partial(self._preloader.shutdown, deadline=deadline)),
            # While other pets are live the retirement timer retries pending
            # video and graphics releases. Only shutdown needs a blocking join.
            ("video workers", partial(self.window.wait_for_video_workers,
                                      deadline=deadline if self.host._shut_down else monotonic())),
            ("session", self._render_session.detach),
            ("audio cache", self._audio_player.clear_cache),
            ("frame cache", self.catalog.clear_frame_cache),
        )

    def _bind_render_revision(self, revision: PackRevision) -> None:
        previous = self._render_session
        session = self.host.render_resources.open_session(self.instance_id, revision)
        self._preloader.set_render_session(session)
        self.window.set_render_session(session)
        self._render_session = session
        self.pack_revision = revision
        previous.detach()

    def _restore_render_session(self) -> None:
        if not self.host.render_resources.is_valid(self.pack_revision):
            revision = self.host.render_resources.bind_catalog(self.catalog, use_reload_batch=False)
            self._bind_render_revision(revision)

    @property
    def body_menu(self):
        if self._body_menu is None:
            self._body_menu = self.menu_controller.create_menu(self.window, instance_id=self.instance_id)
        return self._body_menu

    @property
    def hover_snapshot(self) -> HoverSnapshot:
        return self._presentation.hover_snapshot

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
        self._hit_zone_resolver = HitZoneResolver(
            groups=tuple(prepared.catalog.hit_zones_for(form.key) for form in prepared.catalog.forms)
        )
        self._runtime_repeat_remaining = 0
        self._runtime_step_hold_ms = 0
        self._runtime_hold_until_ms: int | None = None
        self._default_idle_frame = prepared.idle_frame
        self._paused_idle_frame: RenderedFrame | None = None
        self.multiform = prepared.multiform
        self._voice_form = self.multiform.current_form
        self._deferred_showcase_music = False
        self.form_autoplay = prepared.autoplay

    def _prepare_pet(
        self,
        definition: PetDefinition,
        *,
        catalog: AnimationCatalog | None = None,
        overrides: PetOverrides | None = None,
        opening_dpr: float | None = None,
        settings_snapshot: AppSettings | None = None,
    ) -> _PreparedPet:
        settings = self._settings if settings_snapshot is None else settings_snapshot
        media = self._prepare_pet_media(definition, settings, catalog=catalog, opening_dpr=opening_dpr)
        return self._prepare_pet_runtime(definition, media, settings, overrides=overrides)

    def _prepare_pet_media(
        self, definition: PetDefinition, settings: AppSettings, *, catalog: AnimationCatalog | None = None,
        opening_dpr: float | None = None,
    ) -> _PreparedPetMedia:
        """Load and decode immutable opening media without touching the live runtime."""
        resources = self.host.render_resources
        if catalog is None and self.host._catalog_loader == AnimationCatalog.load_definition:
            catalog = AnimationCatalog.load_definition(definition, render_resources=resources)
            revision = catalog.pack_revision
        else:
            if catalog is None:
                catalog = self.host._catalog_loader(definition)
            revision = resources.bind_catalog(catalog)
        record = self._opening_placement or settings.instances.get(self.instance_id)
        form = catalog.default_form
        if record is not None and record.pet_id == catalog.pet_id and any(f.key == record.form_id for f in catalog.forms):
            form = record.form_id
        idle = catalog.idle_action_for(form)
        quality = settings.effects_quality
        frame = catalog.rendered_frame(idle, 0, quality)
        icon = catalog.icon_image()
        if frame.image.isNull() or icon.isNull():
            raise ValueError(f"{catalog.pet_id} 的首帧或预览无法解码。")
        warmed = (
            self._prepare_idle_surfaces(catalog, idle, frame, quality, max(1.0, opening_dpr))
            if opening_dpr is not None else None
        )
        return _PreparedPetMedia(catalog, form, idle, frame, icon, revision, warmed)

    def _prepare_idle_surfaces(
        self, catalog: AnimationCatalog, idle: ActionKey, frame: RenderedFrame, quality: str, dpr: float,
    ) -> _PreparedIdleSurfaces | None:
        cell = catalog.strip_surface_key(idle, 0, quality)
        if cell is None:
            return None
        scale = self.scale_percent
        cache = self.host.render_resources.surface_cache
        free_bytes = cache.max_bytes - cache.bytes_used
        # The held surfaces are not yet in the cache. Charge them to a unique
        # key so two preparations of the same pack cannot share a reservation.
        reservation = object()
        reserved = 0

        def reserve(size: int) -> bool:
            nonlocal reserved
            if size > free_bytes:
                return False
            if size != reserved:
                if not cache.reserve_stream_plan(reservation, {reservation: size}, scale, dpr, owner=reservation):
                    return False
                reserved = size
            return True

        # A custom factory's mask policy is only known after creating the window.
        # Prepare its mask conservatively and let bind discard it if unused.
        mask_needed = self.host._window_factory is not PetWindow or sys.platform != "win32"
        w, h, physical_w, physical_h = surface_sizes(frame, scale, dpr)
        # QImage mono scanlines are 32-bit aligned.
        mask_bytes = ((w + 31) // 32) * 4 * h if mask_needed else 0
        estimated_bytes = physical_w * physical_h * 4 + mask_bytes
        if not reserve(estimated_bytes):
            return None  # Startup still has the exact native frame.
        seen: set[object] = set()
        entries: list[tuple[object, RenderedFrame, QImage, QImage | None]] = []
        held = 0

        def useful(_index: int, key: object) -> bool:
            if key in seen:
                return False
            seen.add(key)
            return reserve(held + estimated_bytes)

        def publish(key: object, compact: RenderedFrame, surface: QImage) -> bool:
            nonlocal held
            if surface.isNull():
                reserve(held)
                return True
            if not reserve(held + _surface_entry_bytes(surface, compact, None) + mask_bytes):
                return False
            mask = window_mask_image(compact, surface, scale, dpr) if mask_needed else None
            size = _surface_entry_bytes(surface, compact, mask)
            if not 0 < size or not reserve(held + size):
                return False
            entries.append((key, compact, surface, mask))
            held += size
            return held + estimated_bytes <= free_bytes

        _, _, atlas, row, col, _ = cell
        warmed = None
        try:
            try:
                catalog.decode_strip_batch(
                    idle, atlas, row, scale, dpr, quality, start_col=col, use_canonical_mirror=True,
                    is_cell_useful=useful, on_frame=publish,
                )
            except (DecodeBudgetExceeded, DecodeBudgetBusy):
                pass  # Startup still has the exact native frame.
            if entries:
                reserve(held)
                warmed = _PreparedIdleSurfaces(scale, dpr, quality, tuple(entries), cache, reservation)
            return warmed
        finally:
            if warmed is None:
                entries.clear()
                cache.release_stream_plan(reservation, owner=reservation)

    def _prepare_pet_runtime(
        self, definition: PetDefinition, media: _PreparedPetMedia, settings: AppSettings,
        *, overrides: PetOverrides | None = None,
    ) -> _PreparedPet:
        catalog = media.catalog
        multiform = MultiformController(
            default_form=catalog.default_form,
            forms=catalog.forms,
            transformations=catalog.transformations,
            sequences=catalog.sequences,
            speaking_actions=definition.speaking_action_ids,
            rng=self._rng,
            form_transition_effect=catalog.form_transition_effect,
            form_rotation_mode=catalog.form_rotation_mode,
            hold_form=not settings.auto_form_switch_enabled,
            now_ms=self._now_ms(),
        )
        if overrides is None:
            overrides = settings.overrides_for(catalog.pet_id)
        self._apply_runtime_tuning(catalog, multiform, overrides=overrides, switch_mode=settings.form_switch_mode)
        if media.form != catalog.default_form:
            # Select only the saved stable form. The live timeline starts after commit.
            multiform.request_form(media.form, now_ms=self._now_ms(), hold_form=not settings.auto_form_switch_enabled,
                                   switch_mode="instant")
        autoplay = self._build_autoplay(catalog, multiform, overrides=overrides)
        return _PreparedPet(media.catalog, media.form, media.idle_action, media.idle_frame, media.icon,
                            media.revision, media.idle_surfaces, multiform, autoplay)

    def _apply_runtime_tuning(
        self, catalog: AnimationCatalog, multiform: MultiformController, *,
        overrides: PetOverrides | None = None, switch_mode: str | None = None,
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
        multiform.set_automatic_switch_mode(self._settings.form_switch_mode if switch_mode is None else switch_mode)

    def _build_autoplay(
        self, catalog: AnimationCatalog, multiform: MultiformController,
        *, overrides: PetOverrides | None = None,
    ) -> AutoplayBucketScheduler:
        if overrides is None:
            overrides = self._settings.overrides_for(catalog.pet_id)
        return self.host._autoplay_factory(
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

    def _action_has_dedicated_audio(self, action: ActionKey | None) -> bool:
        if action is None or action not in self.catalog.action_ids or not self._settings.sound_enabled:
            return False
        definition = self.catalog.definition(action)
        if definition.audio_path is None:
            return False
        if self.music.replaces_action_audio(str(action), instance_id=self.instance_id, generation=self.generation):
            return False
        overrides = self._settings.overrides_for(self.catalog.pet_id)
        if action in overrides.muted_actions:
            return False
        return not self.host._pack_media_blocked(definition.audio_path)

    def _dedicated_audio_action_active(self) -> bool:
        if self._sounding_action is not None:
            return True
        if (not self._playback.action_visual_only
                and self.timeline.action is not None
                and self._action_has_dedicated_audio(self.timeline.action)):
            return True
        return (
            self._pending_playback is not None
            and self._action_has_dedicated_audio(self._pending_action)
        )

    def _on_action_audio_finished(self) -> None:
        handle, self._sfx_handle = self._sfx_handle, None
        if handle is not None:
            self.host.sfx_arbitrator.finish(handle)
        self._sounding_action = None
        self._sync_music_ducking()

    def _stop_action_audio(self) -> None:
        self._music_replaced_action = None
        if self._sfx_handle is None:
            self._audio_player.stop()
        else:
            self.host.sfx_arbitrator.stop(self._sfx_handle)
        self._on_action_audio_finished()

    def _interrupt_voice(self) -> None:
        self.voice.release_media()

    def _sync_music_ducking(self) -> None:
        self.host._sync_music_ducking()

    def _on_voice_busy_changed(self, busy: bool) -> None:
        self._sync_music_ducking()
        if not busy and not self._shut_down:
            self.ui.pet_visibility_changed(self.instance_id)

    def _speak(
        self, *, clip_id: str | None = None, category: str | None = None,
        trigger: str | None = None, action: ActionKey | None = None, autoplay: bool = False,
        allow_speaking_action: bool = True, triggers: tuple[str, ...] = (),
    ) -> bool:
        pack = self.catalog.voice_pack
        if (
            pack is None or self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}
            or self._paused_idle_frame is not None
        ):
            return False
        if autoplay and (self._dedicated_audio_action_active() or self._playback.showcase_active):
            return False
        if self.host._pack_media_blocked(pack.manifest_path):
            return False
        form = self._current_form()
        generation = self.generation
        timeline_serial = self._timeline_serial
        form_serial = self._voice_form_serial

        def is_valid() -> bool:
            if (
                self.is_stale(generation) or self._shut_down
                or self.catalog.voice_pack is not pack or self._current_form() != form
                or self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}
                or self._paused_idle_frame is not None or self.host._pack_media_blocked(pack.manifest_path)
            ):
                return False
            if not autoplay:
                return True
            if (
                not self._started or self._dedicated_audio_action_active() or self._playback.showcase_active
                or self.window.isMinimized()
                or ((self._visual_suspended or not self.window.isVisible()) and not self._applying_pin)
            ):
                return False
            if trigger == "interaction":
                return (
                    action is not None and action == self.timeline.action == self.current_action
                    and timeline_serial == self._timeline_serial
                    and not self.timeline.advance(
                        self._playback.adjusted_time(self, self._now_ms()), self.catalog.spec(action),
                    ).finished
                )
            if trigger == "form_change":
                return form_serial == self._voice_form_serial
            return True

        started = self.voice.speak(
            pack, form_id=form, form_speaking_action=self.catalog.speaking_action_for(form),
            action_id=action if autoplay or trigger == "click" or "click" in triggers else (action or self.current_action),
            clip_id=clip_id, category=category, trigger=trigger, triggers=triggers, autoplay=autoplay,
            allow_speaking_action=allow_speaking_action,
            is_valid=is_valid,
        )
        if started and not autoplay and self._sounding_action is not None:
            self._stop_action_audio()
        return started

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
        if kind == "music_import":
            self._import_music_command(command)
            return
        if not self.music.has_music_for(self.instance_id):
            return
        route = {"instance_id": self.instance_id, "generation": self.generation}
        if kind == "music_next":
            self.music.next_track(**route)
        elif kind == "music_toggle":
            self.music.toggle_paused(**route)
        elif kind == "music_select" and command.value:
            self.music.play_track(str(command.value), **route)
        elif kind == "music_remove" and command.value:
            self.music.remove_custom_track(str(command.value), **route)

    def _import_music_command(self, command: MenuCommand) -> None:
        route = {"instance_id": self.instance_id, "generation": self.generation}
        if not self.music.can_import_for(**route):
            return
        binding = self._playback_binding(), self._current_form()
        if command.value:
            raw = command.value if isinstance(command.value, (list, tuple)) else [command.value]
        else:
            parent = self.ui.hub or self.ui.popover or self.window
            raw, _ = QFileDialog.getOpenFileNames(
                parent,
                "导入本地音乐曲目",
                "",
                "音频文件 (*.mp3 *.wav *.ogg *.flac *.m4a);;所有文件 (*.*)",
            )
        paths = [Path(p) for p in raw if p]
        if (
            paths and not self._shut_down and self.host.instance_router.get(self.instance_id) is self
            and binding == (self._playback_binding(), self._current_form())
        ):
            import_tracks = getattr(self.music, "import_tracks_async", None) or self.music.import_tracks
            import_tracks(paths, **route)

    @property
    def owns_form_music(self) -> bool:
        owner = self.music.owner
        return owner is not None and owner.kind == "form" and (
            owner.instance_id, owner.generation
        ) == (self.instance_id, self.generation)

    @property
    def holding_form_for_song(self) -> bool:
        return self.music.holds_form(self.instance_id, self.generation)

    def _sync_form_music(self) -> None:
        if not self._shut_down and not self.host._pack_media_blocked(self.catalog.manifest_path):
            if self._playback.showcase_active and self.music.paused:
                self._deferred_showcase_music = True
                return
            self._deferred_showcase_music = False
            self.music.sync_context(self.pet_id, self._current_form(), self.catalog.music_pack,
                                    instance_id=self.instance_id, generation=self.generation)

    def _can_restore_after_track(self, *, resident_boundary: bool) -> bool:
        if self._visual_suspended or self._pending_transaction is not None:
            return False
        if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE:
            return resident_boundary and self.multiform.playing_resident
        return self.behavior.mode is not BehaviorMode.MANUAL_ACTION

    def _retry_form_track_restore(
        self, owner: MusicOwner | None = None, *, resident_boundary: bool = False, retry_exit: bool = False,
    ) -> None:
        if owner is None:
            owner = self.music.pending_form_restore(self.instance_id)
            # Only reissue a cancelled exit at a recovery boundary. A failed
            # opening must not continuously resubmit its own decode.
            if owner is None or not (retry_exit or self.music.is_finished_track(owner, owner.track_token)):
                return
        if (self.host.instance_router.get(self.instance_id) is not self
                or owner.generation != self.generation or owner.form_id != self.stable_form_id
                or self.window.body_click_pending or self.multiform.exit_requested
                or not self._can_restore_after_track(resident_boundary=resident_boundary)):
            return
        self.music.mark_form_exit_requested(owner)
        self._on_form_track_finished()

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
        now_ms = self._now_ms()
        command = self.multiform.request_restore(now_ms, manual=False)
        if command is not None:
            with self._recover_atlas_errors():
                self._execute_runtime_command(command)
                self.form_autoplay.reset(now_ms)
        self._schedule_autonomous()

    def _sync_voice_form(self, *, autoplay: bool = False, click_voice_token: int | None = None) -> None:
        # Media can follow the runtime before its first frame is ready for persistence.
        self._sync_form_music()
        form = self._current_form()
        if self._voice_form != form:
            self._voice_form = form
            self._voice_form_serial += 1
            self.host._publish_input_snapshot()
            self.ui.runtime_changed(self.instance_id)
            if click_voice_token is not None and self.voice.continue_in_form(click_voice_token, form):
                return
            self._interrupt_voice()
            if autoplay and self.catalog.has_voice and self._started and not self._handling_click_action:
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
            return self._play_form_request(command, instant=switch_mode == "instant", manual=manual)
        if command is None:
            return False
        with self._recover_atlas_errors():
            self._execute_runtime_command(command, manual=manual)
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
                return self._trigger_action(
                    self.catalog.resolve_action(action), manual=True, target_form=None,
                ) is not False
            return False
        # A sequence can replace queued choreography at its already pending boundary.
        if manual and switch_mode is None and not self.multiform.has_queued_choreography:
            switch_mode = self._settings.form_switch_mode
        command = self.multiform.request_sequence(
            key, manual=manual, now_ms=self._now_ms(), switch_mode=switch_mode
        )
        if switch_mode is not None:
            return self._play_form_request(command, instant=switch_mode == "instant", manual=manual)
        if command is None:
            return False
        with self._recover_atlas_errors():
            self._execute_runtime_command(command, manual=manual)
            self._defer_autonomous()
            return True
        return False

    def _request_form(
        self, form: str, action: ActionKey | None = None, *, music_resume_token: int | None = None,
    ) -> None:
        if self._paused_idle_frame is not None:
            return
        opening = self._pending_grouped_opening() or self._pending_video_opening()
        if opening and self.multiform.form_request_is_noop(form, action, self._settings.form_switch_mode):
            return
        if opening:
            self._cancel_playback_preload(resume_pacing=False)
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
            music_resume_token=music_resume_token,
        )
        self._play_form_request(command, instant=instant, manual=True)
        if (cancelled or opening) and command is None:
            self._playback.resume_base(self)
            self._restore_behavior_timers()

    def _play_form_request(self, command: RuntimeCommand | None, *, instant: bool, manual: bool | None = None) -> bool:
        if command is None:
            self.ui.runtime_changed(self.instance_id)
            return False
        self._playback.fixed_look_degrees = None
        self._playback.live_gaze_active = False
        self._playback.last_cursor_position = self.host._cursor_position()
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
            self._execute_runtime_command(command, manual=manual)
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

    def _execute_runtime_command(self, command: RuntimeCommand, *, manual: bool | None = None) -> None:
        self._playback.execute_runtime_command(self, command, manual=manual)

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
        frame = getattr(self, "_paused_idle_frame", None)
        if frame is None:
            catalog, form = self.catalog, self._current_form()
            idle = catalog.idle_action_for(form)
            frame = catalog.cached_rendered_frame(idle, 0, "simplified")
            if frame is None and self.behavior.mode is BehaviorMode.DRAGGING:
                # Drag must never wait for a decode. Strip effects from a resident
                # idle, including the opening pose retained across cache eviction.
                frame = catalog.cached_rendered_frame(idle, 0, "full")
                if frame is None and any(
                    self._default_idle_frame.identity == catalog.frame_request_key(idle, 0, quality)
                    for quality in ("full", "simplified")
                ):
                    frame = self._default_idle_frame
            # The next base tick can request the idle asynchronously when cleanup is cold.
            if (frame is None and self.behavior.mode is not BehaviorMode.DRAGGING
                    and not getattr(self, "_in_playback_tick", False)):
                frame = self._prepare_live_pose(partial(catalog.rendered_frame, idle, 0, "simplified"))
            if frame is not None:
                frame = frame.body_only()
        if frame is not None:
            self._presentation.displayed_frame = None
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
            self.ui.runtime_changed(self.instance_id)
        if show_cleanup:
            self._show_cleanup_frame()
        return True

    def _cancel_runtime_for_action(self) -> bool:
        binding = self._playback_binding()
        self._hard_cancel_runtime(show_cleanup=False)
        if self._shut_down or binding != self._playback_binding():
            return False
        # Cancellation can advance the token itself. Validate across the cold pose wait.
        token = self._playback_token
        self._show_cleanup_frame()
        return (not self._shut_down and binding == self._playback_binding()
                and token == self._playback_token)

    def start(self, *, startup: bool = False) -> None:
        if self._started or self._shut_down:
            return
        self._started = True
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
        with self._recover_atlas_errors():
            overlay = self.multiform.transition_overlay
            visual = self.catalog.form_transition_effect.action if overlay is not None else opening
            identity = self.catalog.frame_request_key(visual, 0, self._effects_quality(), overlay=overlay)
            current = self.window.current_frame
            if current is not None and current.identity == identity:
                self._finish_start(opening)
            else:
                self._start_when_ready(opening, PlaybackOwner.BASE, lambda: self._finish_start(opening), overlay=overlay)

    def _finish_start(self, opening: ActionKey) -> None:
        if self._paused_idle_frame is not None:
            return
        overlay = self.multiform.transition_overlay
        self._show_cached_pose(opening, 0, overlay=overlay)
        if self._restoring_form:
            if not self.host._pack_media_blocked(self.catalog.manifest_path):
                self.music.register_context_silently(
                    self.pet_id, self._current_form(), self.catalog.music_pack,
                    instance_id=self.instance_id, generation=self.generation,
                )
        else:
            self._sync_form_music()
        self.window.flush_opening_pose()
        self._playback.start(opening, self._now_ms())
        if opening == self.catalog.idle_action_for(self._current_form()):
            self._prefetch_action_opening(opening, pin_resident=True)
        self._restoring_form = False
        if self.window.current_frame is not None:
            self._commit_displayed_form(self.window.current_frame)
        if self.catalog.has_audio and self._settings.sound_enabled:
            self._pending_audio = iter(dict.fromkeys(self._catalog_audio_paths(self.catalog)))
            self._audio_warmup.start(1500)
        self._sync_animation_timer_pacing()
        self._sync_gaze_timer()
        self._schedule_wander()
        self._schedule_autonomous()

    def chat_action_ids(self) -> tuple[str, ...]:
        return tuple(map(str, self.catalog.chat_actions_for(self.stable_form_id)))

    def play_chat_action(self, action_id: str) -> None:
        grant = self.host.voice_arbitrator.active_grant
        if (self._shut_down or self._paused_idle_frame is not None or self.multiform.busy
                or self._playback.showcase_active or self._dedicated_audio_action_active()
                or self.behavior.mode not in (BehaviorMode.IDLE, BehaviorMode.GAZE, BehaviorMode.WANDER)
                or (grant is not None and grant.instance_id == self.instance_id and grant.kind == "voice")
                or action_id not in self.chat_action_ids()):
            return
        with self._recover_atlas_errors():
            self._playback.play_action(self, action_id, defer_autonomous=True, visual_only=True)

    def trigger_action(
        self, action: ActionKey, *, manual: bool = True, target_form: str | None = None,
        from_single_click: bool = False, click_triggers: tuple[str, ...] = ("click",),
    ) -> None:
        if self._paused_idle_frame is not None:
            return
        music_resume_token = (
            self.music.action_resume_token(self.instance_id) if manual and action is not ActionId.RANDOM else None
        )
        # An instant form switch can request its own voice during action dispatch.
        # The click owns this decision even when routed directly through the host.
        previous_click = self._handling_click_action
        self._handling_click_action = previous_click or from_single_click
        try:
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
                        music_resume_token=music_resume_token,
                    )
                    if transition is False:
                        return
                elif cancelled:
                    self._playback.resume_base(self)
                if from_single_click and self.catalog.has_voice:
                    token = None
                    dedicated_audio = (
                        self._dedicated_audio_action_active()
                        or (resolved is not None and self._action_has_dedicated_audio(resolved))
                    )
                    if dedicated_audio:
                        if self.voice.busy:
                            self._interrupt_voice()
                    else:
                        idle_action = self.catalog.idle_action_for(self._current_form())
                        allow_speaking = resolved is None or resolved == idle_action
                        if self._settings.voice_on_click_enabled and self._speak(
                            triggers=click_triggers, action=resolved, allow_speaking_action=allow_speaking,
                        ):
                            token = self.voice.utterance_id
                    if transition is not None and self._current_form() != transition.to_form:
                        self._playback.click_transition = (transition, token)
        finally:
            self._handling_click_action = previous_click

    def _trigger_action(
        self, resolved: ActionKey, *, manual: bool, target_form: str | None, interaction_voice: bool = True,
        music_resume_token: int | None = None,
    ) -> PetTransformationDefinition | Literal[False] | None:
        """Return the transition for click voice, or False if superseded during cleanup."""
        if not manual and (
            is_manual_only_action(self.catalog.pet_id, resolved)
            or self._effective_action_weight(resolved, 1) <= 0
        ):
            return
        if target_form is not None and target_form not in self.catalog.forms_for_action(resolved):
            raise ValueError(f"action {resolved} does not belong to form {target_form}")
        if manual and self.catalog.has_form_bursts and target_form is None:
            requested = self.catalog.definition(resolved)
            if requested.role is ActionRole.BURST_MOVE:
                # An unbound explicit motion can be performed on its own.
                owners = self.catalog.forms_for_action(resolved)
                if owners and self._current_form() not in owners:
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
                if not self._cancel_runtime_for_action():
                    return False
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
                self._request_form(owner, resolved, music_resume_token=music_resume_token)
                return
        if self.multiform.busy and not self._cancel_runtime_for_action():
            return False
        self._playback.play_action(
            self, resolved, manual=manual, defer_autonomous=True, interaction_voice=interaction_voice,
            music_resume_token=music_resume_token,
        )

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
                self._execute_runtime_command(command, manual=True)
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
                and not self.host._pack_media_blocked(self.catalog.manifest_path)):
            with self._recover_atlas_errors():
                if self._pending_grouped_opening() or self._pending_video_opening():
                    self._cancel_playback_preload(resume_pacing=False)
                self._playback.start_showcase(self)

    def _cancel_showcase(self) -> bool:
        return self._playback.cancel_showcase(self)

    def _on_body_pressed(self) -> None:
        self.host.instance_router.set_focused(self.instance_id)
        with self._recover_atlas_errors():
            if self._cancel_showcase():
                self._playback.resume_base(self)

    def _on_body_released(self) -> None:
        # A left press can still become a drag and change the retained form.
        self._commit_displayed_form(self.window.current_frame)

    def begin_wander(self) -> None:
        if self._paused_idle_frame is None:
            with self._recover_atlas_errors():
                self._playback.begin_wander(self)

    def _wander_timeout(self) -> None:
        if self._visual_suspended:
            self._hidden_deadlines.add("wander")
        elif delay := self.window.click_retry_delay_ms:
            if self._playback._can_wander(self) and not self._showcase_active and self.wander_target is None:
                self.wander_timer.start(delay)
        else:
            self.begin_wander()

    def handle_menu(self, command: MenuCommand) -> None:
        if self._shut_down:
            return
        self.window.cancel_pending_click()
        previous = self._settings
        try:
            if command.kind == "pet":
                # A staged candidate can fail while the active pet remains healthy.
                self._dispatch_menu(command)
            else:
                with self._recover_atlas_errors():
                    self._dispatch_menu(command)
        finally:
            if self._settings is not previous:
                self.host.tuning.settingsChanged.emit()

    def _dispatch_menu(self, command: MenuCommand) -> None:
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
                self.host._settings = updated
                self.host._schedule_save_settings()
            else:
                updated = replace(self._settings, **{command.target: bool(command.value)})
                self.host._apply_preference(updated)
            for pet in self.host.instance_router.instances.values():
                pet.voice.configure(updated)
            self.ui.refresh()
            return
        if command.kind in {
            "pet", "about", "form", "form_switch_mode", "form_music_mode",
        } or (
            command.kind == "toggle"
            and command.target in {"menu_details_enabled", "auto_update_check_enabled"}
        ):
            try:
                self._dispatch_menu_command(command)
            finally:
                self.ui.refresh()
            return
        if command.kind in {"action", "preview_action", "sequence", "transformation", "restore_form",
                            "look", "free_look", "center"} and not self._showcase_active:
            self._interrupt_wander(reschedule=False)
        try:
            self._dispatch_menu_command(command)
        finally:
            # Each recipient already repaired its timers when gaze was disabled.
            if not (command.kind == "toggle" and command.target == "gaze_enabled" and not command.value):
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
                    self.multiform.cancel_preserving_form(self._now_ms())
                    self._finish_scripted_playback()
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
        if kind == "form_switch_mode":
            if command.value not in VALID_FORM_SWITCH_MODES:
                raise ValueError(f"unsupported form switch mode: {command.value}")
            updated = replace(self._settings, form_switch_mode=command.value)
            self.host._apply_preference(updated)
            return
        if kind == "form_music_mode":
            mode = str(command.value or "").strip().lower()
            if mode not in VALID_FORM_MUSIC_MODES:
                raise ValueError(f"unsupported form music mode: {command.value}")
            updated = replace(self._settings, form_music_mode=mode)
            self.host._apply_preference(updated)
            self.music.configure(
                sound_enabled=updated.sound_enabled,
                form_music_mode=mode,
            )
            for pet in self.host.instance_router.instances.values():
                pet._schedule_autonomous()
            return
        if kind == "toggle":
            self._dispatch_toggle(command.target, bool(command.value))
            return
        if kind == "scale":
            if (self._pending_grouped_opening() or self._pending_video_opening()
                    or self._opening_runway is not None or self._strip_playhead is not None
                    or self._dpr_refresh is not None):
                self._cancel_playback_preload(resume_pacing=False)
            self._preview_scale_percent = None
            anchor, self._preview_scale_anchor = self._preview_scale_anchor, None
            clamped = clamp_scale_percent(int(command.value))
            self.scale_percent = clamped
            if self.instance_id in self._settings.instances:
                self.host.update_instance_settings(self.instance_id, scale_percent=clamped)
            dpr = max(1.0, float(self.window.devicePixelRatioF()))
            self._preloader.retarget(clamped, dpr, cap_to_native=self._cap_to_native())
            self._rescale_current_frame(async_rehydrate=self._started)
            self._sync_animation_timer_pacing()
            if anchor is not None:
                self.window.move_anchor(anchor)
                self._refresh_hover_snapshot()
            self._recover_window_visibility()
            self._save_window_position()
            self.host._schedule_save_settings()
            return
        if kind == "pet":
            self._switch_pet(str(command.value))
            return
        if kind == "animation_speed":
            self.host._settings = replace(self._settings, animation_speed=str(command.value))
            self.host._schedule_save_settings()
            return
        if kind == "effects_quality":
            value = str(command.value)
            if value not in {"full", "simplified"}:
                raise ValueError(f"unsupported effects quality: {value}")
            if value == self._settings.effects_quality:
                return
            if self._pending_grouped_opening() or self._pending_video_opening():
                self._cancel_playback_preload(resume_pacing=False)
            self.host._apply_preference(replace(self._settings, effects_quality=value))
            self._preloader.demote_resident_except(
                tag_predicate=lambda tag: isinstance(tag, tuple) and len(tag) >= 2 and tag[1] == value
            )
            self._alpha_cache.clear()
            self._presentation.displayed_frame = None
            self._render_current_frame()
            self._sync_animation_timer_pacing()
            return
        if kind == "movement_speed":
            self.host._settings = replace(self._settings, movement_speed=str(command.value))
            self.host._schedule_save_settings()
            return
        if kind == "wander_intensity":
            value = str(command.value)
            if value not in _WANDER_PROFILES:
                raise ValueError(f"unsupported wander intensity: {value}")
            self.host._settings = replace(self._settings, wander_intensity=value)
            self.host._schedule_save_settings()
            return
        if kind == "gaze_mode":
            value = str(command.value)
            if value not in {"active", "always"}:
                raise ValueError(f"unsupported gaze mode: {value}")
            self.host._settings = replace(self._settings, gaze_mode=value)
            self.host._schedule_save_settings()
            self._playback.last_cursor_position = self.host._cursor_position()
            self._playback.last_cursor_move_ms = self._now_ms()
            self._playback.live_gaze_active = False
            self.gaze_smoother.reset()
            return
        if kind == "center":
            self.center_on_cursor_screen()
            return
        if kind == "about":
            if self.host._about_dialog is QMessageBox.about:
                self.ui.open_hub("about", instance_id=self.instance_id)
                return
            names = "、".join(display_name for _, display_name in self.host.pet_choices)
            self.host._about_dialog(
                self.window,
                f"关于{PRODUCT_NAME}",
                f"{PRODUCT_NAME} {PRODUCT_VERSION}\n"
                f"可用宠物：{len(self.host.pet_choices)}（{names}）",
            )
            return
        raise ValueError(f"unsupported menu command: {kind}")

    def _switch_pet(self, pet_id: str, *, force: bool = False) -> None:
        if self.host.storage_migration.state.phase == "switching" or self._shut_down:
            return
        snapshot = self.host._pet_snapshot
        definition = snapshot.by_id(pet_id)
        if definition is None:
            raise ValueError(f"unknown pet: {pet_id}")
        if self.host._definition_blocked(definition):
            return
        self._selection_token += 1
        token = self._selection_token
        if (
            not force
            and self._paused_idle_frame is None
            and self.deferred_pet_id is None
            and pet_id == self.pet_id
            and self.catalog.pet_id == pet_id
        ):
            if self.migrated_missing_pet_id is not None:
                self.migrated_missing_pet_id = None
                self.ui.refresh(force=True)
            return
        reload_revision = (force or self._paused_idle_frame is not None) and pet_id == self.pet_id
        settings = self._settings
        generation, revision = self.generation, self.pack_revision
        registry = self.host.pet_registry

        def prepare() -> _PreparedPetMedia:
            catalog = registry.load_inspected_catalog(snapshot, definition) if isinstance(registry, PetRegistry) else None
            return self._prepare_pet_media(definition, settings, catalog=catalog)

        def current() -> bool:
            latest = self._settings
            return (not self._shut_down and self.host.instance_router.get(self.instance_id) is self
                    and (token, generation, revision) == (self._selection_token, self.generation, self.pack_revision)
                    and snapshot is self.host._pet_snapshot and registry is self.host.pet_registry
                    and settings.instances.get(self.instance_id) == latest.instances.get(self.instance_id)
                    and settings.effects_quality == latest.effects_quality
                    and settings.pack_storage_dir == latest.pack_storage_dir
                    and (pet_id in settings.hd_pack_pets) == (pet_id in latest.hd_pack_pets)
                    and (pet_id in settings.uhd_pack_pets) == (pet_id in latest.uhd_pack_pets)
                    and not self.host._definition_blocked(definition))

        with (self.host.render_resources.reloading(pet_id) if reload_revision else nullcontext()) as publish:
            try:
                media = self.host._prepare_directory_media(definition, prepare)
            except Exception:
                if current():
                    raise
                return
            if not current() or not self.host.render_resources.is_valid(media.revision):
                return
            prepared = self._prepare_pet_runtime(definition, media, self._settings)
            self._commit_pet(
                definition, prepared, replace(self.placement_settings(self._settings), pet_id=pet_id),
                publish=publish,
            )
        self.migrated_missing_pet_id = None
        snapshot.previews.capture(pet_id, prepared.icon)
        self.ui.reanchor_popover(self.instance_id)

    def _commit_pet(
        self, definition: PetDefinition, prepared: _PreparedPet, settings: AppSettings,
        *, publish: Callable[[], None] | None = None,
    ) -> None:
        record = self._settings.instances.get(self.instance_id)
        updated = self._settings
        if record is not None:
            record = replace(record, pet_id=definition.pet_id, form_id=prepared.multiform.current_form)
            updated = replace(updated, instances={**updated.instances, self.instance_id: record})
        target = ReloadTarget(self, definition, prepared, settings, definition.pet_id)
        with self._stage_preview_reset(settings), self._stage_reload(target) as (presentation, session):
            restart = self._finish_reload(target, presentation, session)
            if record is not None:
                self.host._save_settings(updated, preserve_deferred=False)
        self.host._settings = updated
        self._restoring_form = False  # An explicit pet selection starts normal idle media.
        if publish is not None:
            try:
                publish()
            except Exception:
                self.host.logger.exception("Could not publish the selected render revision")
                self.host.render_resources.invalidate_revision(prepared.revision)
        restart()

    @contextmanager
    def _stage_preview_reset(self, settings: AppSettings) -> Iterator[None]:
        """Use the committed placement without cancelling an active render request."""
        preview = self._preview_scale_percent
        if preview is None:
            yield
            return
        frame, position = self.window.current_frame, self.window.pos()
        surface, mask = self.window.displayed_surface
        anchor, body = self._preview_scale_anchor, self._preview_body_rect
        with QSignalBlocker(self.window):
            try:
                self._preview_scale_percent = self._preview_scale_anchor = self._preview_body_rect = None
                if frame is not None:
                    self.window.set_frame(frame, settings.scale_percent, preview=True)
                if anchor is not None:
                    self.window.move_anchor(anchor)
                yield
            except BaseException:
                self._preview_scale_percent, self._preview_scale_anchor, self._preview_body_rect = preview, anchor, body
                if frame is not None:
                    self.window.set_frame(frame, preview, preserve_anchor=False, preview=True,
                                          prescaled=surface, prescaled_mask=mask)
                self.window.move(position)
                raise

    @contextmanager
    def _stage_reload(self, target: ReloadTarget) -> Iterator[tuple[PetPresentation, DecodeSession]]:
        previous = self._render_session
        old_runtime = {name: getattr(self, name) for name in (
            "catalog", "definition", "generation", "pack_revision", "requested_pet_id", "deferred_pet_id",
            "migrated_missing_pet_id", "_presentation", "_pet_icon", "_render_session", "_playback", "behavior",
            "timeline", "gaze_smoother", "_motion", "wander_planner", "multiform", "form_autoplay", "_voice_form",
            "_hit_zone_resolver", "_wallpaper_form",
            "_default_idle_frame", "_paused_idle_frame", "_runtime_repeat_remaining", "_runtime_step_hold_ms",
            "_runtime_hold_until_ms", "_preview_scale_percent", "_preview_scale_anchor", "_preview_body_rect",
            "_restoring_form", "_deferred_showcase_music",
        )}
        session = self.host.render_resources.open_session(self.instance_id, target.prepared.revision)
        try:
            with QSignalBlocker(self.window), self._stage_pet_window(target.prepared, target.placement) as presentation:
                try:
                    self.window.set_render_session(session)
                    yield presentation, session
                except BaseException:
                    for name, value in old_runtime.items():
                        setattr(self, name, value)
                    self.window.set_render_session(previous)
                    raise
        except BaseException:
            session.detach()
            raise

    def _finish_reload(
        self, target: ReloadTarget, presentation: PetPresentation, session: DecodeSession,
    ) -> Callable[[], None]:
        # Switch logical ownership while the old runtime and its reader session
        # can still be restored. Start media and timers only after persistence.
        previous = self._render_session
        previous_generation = self.generation
        previous_multiform = self.multiform
        playback = PlaybackCoordinator(
            BehaviorEngine(wander_enabled=self._settings.wander_enabled),
            AnimationTimeline(on_start=self._on_timeline_action_started),
        )
        playback.last_cursor_position = self._playback.last_cursor_position
        playback.last_cursor_move_ms = self._playback.last_cursor_move_ms
        self._playback = playback
        self.behavior, self.timeline, self.gaze_smoother = playback.behavior, playback.timeline, playback.gaze_smoother
        self._motion = WanderMotion(WanderPlanner(self._rng))
        self.wander_planner = self._motion.planner
        self.catalog, self.definition = target.prepared.catalog, target.definition
        self._presentation, self._pet_icon = presentation, target.prepared.icon
        self._render_session, self.pack_revision = session, target.prepared.revision
        self._preview_scale_percent = None
        self._preview_scale_anchor = None
        self._preview_body_rect = None
        self.requested_pet_id = target.requested_pet_id
        self.deferred_pet_id = None
        if self.migrated_missing_pet_id == self.requested_pet_id:
            self.migrated_missing_pet_id = None
        self._set_pet_playback(target.prepared)
        self._restoring_form = True
        return partial(self._restart_committed_reload, target.prepared, previous, previous_generation, previous_multiform)

    def _restart_committed_reload(
        self, prepared: _PreparedPet, previous: DecodeSession, previous_generation: int,
        previous_multiform: MultiformController,
    ) -> None:
        try:
            self.bump_generation()
            if not self.host.render_resources.is_valid(self.pack_revision):
                raise RuntimeError("The committed render revision is unavailable")
            self._resume_reload(prepared, previous_generation, previous_multiform)
        except Exception:
            self.host.logger.exception("Could not restart playback for %s", self.instance_id)
            # The new idle frame is already staged. Keep it visible and enable
            # the same recoverable retry path as an atlas playback failure.
            self._paused_idle_frame = prepared.idle_frame
            self._restoring_form = False
            for timer in (self.animation_timer, self.gaze_timer, self.wander_timer, self.autonomous_timer, self._audio_warmup):
                timer.stop()
            for release in (
                self._stop_action_audio,
                partial(self.music.release_instance, self.instance_id, previous_generation),
                partial(self.voice.release_media, reset_context=True),
            ):
                try:
                    release()
                except Exception:
                    self.host.logger.exception("Could not release playback media for %s", self.instance_id)
            self._failed_reload_context = (self.pet_id, self.stable_form_id, self.generation)
            self.publish_committed_context()
            self.host.tray.show_message(
                PRODUCT_NAME, f"「{self.catalog.display_name}」播放已暂停。请重新扫描灵伴资源以重试。",
            )
        finally:
            previous.detach()

    def _resume_reload(
        self, prepared: _PreparedPet, previous_generation: int, previous_multiform: MultiformController,
    ) -> None:
        self.animation_timer.stop()
        self._animation_deadline = None
        self.wander_timer.stop()
        self.autonomous_timer.stop()
        self._pending_transaction = None
        self._reset_strip_selection()
        self._pack_paused_opening = None
        self._pack_paused_timers = None
        self._opening_surface = None
        self._last_resident_form = None
        self._walk_form = None
        self._walk_rows = []
        self._walk_clips = []
        self._playback_token += 1
        self._preloader.set_render_session(self._render_session)
        if previous_multiform.engaged:
            previous_multiform.hard_cancel(self._now_ms())
        self.window.cancel_pending_click()
        self.voice.release_media(reset_context=True)
        self.music.release_instance(self.instance_id, previous_generation)
        self._stop_action_audio()
        self._audio_player.clear_cache()
        self._audio_warmup.stop()
        self._pending_audio = iter(())
        if self._started and self._settings.sound_enabled:
            self._pending_audio = iter(dict.fromkeys(self._catalog_audio_paths(self.catalog)))
            self._audio_warmup.start(1500)
        try:
            self._playback.start(prepared.idle_action, self._now_ms())
            self._sync_form_music()
        finally:
            self._restoring_form = False
            self.publish_committed_context()
            self._sync_animation_timer_pacing()
            self._sync_gaze_timer()
            self._schedule_wander()
            self._schedule_autonomous()

    @contextmanager
    def _stage_pet_window(self, prepared: _PreparedPet, settings: AppSettings) -> Iterator[PetPresentation]:
        # Keep the old timeline, audio and published hover snapshot live until
        # reversible window updates and the atomic settings write have succeeded.
        old_frame = self.window.current_frame
        old_surface, old_mask = self.window.displayed_surface
        old_position = self.window.pos()
        old_scale = self.window.scale_percent
        previewing = self._preview_scale_percent is not None
        old_catalog = self.catalog
        rng_state = self._rng.getstate()
        undo: list[Callable[[], object]] = []
        presentation = PetPresentation(self.window)

        def restore_frame() -> None:
            try:
                if old_frame is not None:
                    self.window.set_frame(old_frame, old_scale, preserve_anchor=False, preview=previewing,
                                          prescaled=old_surface, prescaled_mask=old_mask)
            finally:
                self.window.move(old_position)

        def restore_window() -> None:
            self.window.set_catalog(old_catalog)
            restore_frame()

        try:
            prepared.autoplay.reset(self._now_ms())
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
            if self.host.instance_router.primary_instance_id == self.instance_id:
                undo.append(
                    lambda: self.host.tray.set_companion_icon(self._pet_icon, old_catalog.display_name)
                )
                self.host.tray.set_companion_icon(prepared.icon, prepared.catalog.display_name)
            presentation.refresh_hover_snapshot(self.host._cursor_position())
            yield presentation
        except BaseException:
            for restore in reversed(undo):
                try:
                    restore()
                except Exception:
                    self.host.logger.exception("Could not restore the previous pet window")
            self._rng.setstate(rng_state)
            raise

    def center_on_cursor_screen(self) -> None:
        try:
            area = self.host._screens.area_at(self.host._cursor_position())
        except RuntimeError:
            return
        self._motion.finish_manual_burst(self, snap=False)
        self._move_window(center_position(area, self._pet_size()))
        self.ui.reanchor_popover(self.instance_id)
        self._save_window_position()
        self.host._schedule_save_settings()

    def _dispatch_toggle(self, target: str | None, enabled: bool) -> None:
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
        if target == "always_on_top":
            self.always_on_top = enabled
            if self.host.primary_instance is self:
                self.host._settings = replace(self._settings, always_on_top=enabled)
                self.host._schedule_save_settings()
            self._apply_pin()
            self.ui.refresh()
            return
        updated = replace(self._settings, **{target: enabled})
        if target in {
            "menu_details_enabled",
            "auto_update_check_enabled",
            "sound_enabled",
            "auto_form_switch_enabled",
        }:
            self.host._apply_preference(updated)
        else:
            self.host._settings = updated
            self.host._schedule_save_settings()
        if target in {"menu_details_enabled", "auto_update_check_enabled"}:
            return
        if target == "hover_digits_enabled":
            effective = enabled and self.host._hook_available
            self.host._session_hover_digits_enabled = effective
            if effective and self.host._hook_started:
                self.host._publish_input_snapshot()
            # After first use keep the worker available for paired releases.
            self.host.hook.set_enabled(effective)
            self.host._ensure_keyboard_hook()
        elif target == "sound_enabled":
            self.music.configure(sound_enabled=enabled)
        for pet in self.host.instance_router.instances.values():
            pet._apply_behavior_toggle(target, enabled)

    def _apply_behavior_toggle(self, target: str, enabled: bool) -> None:
        if target == "wander_enabled":
            if not enabled:
                if self._cancel_showcase():
                    self._playback.resume_base(self)
                self._interrupt_wander(reschedule=False)
            self.behavior.set_wander_enabled(enabled)
            if not self._showcase_active:
                self._motion.reset()
            if enabled:
                self._schedule_wander()
            else:
                self.wander_timer.stop()
        elif target == "gaze_enabled":
            self._playback.last_cursor_position = self.host._cursor_position()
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
                self._on_action_audio_finished()
        self._sync_gaze_timer()
        self._render_current_frame()
        if target == "gaze_enabled" and not enabled:
            self._restore_behavior_timers()
        else:
            self._schedule_autonomous()

    def _apply_pin(self) -> None:
        flag = Qt.WindowType.WindowStaysOnTopHint
        if self._applying_pin or bool(self.window.windowFlags() & flag) == self.always_on_top:
            return
        visible = self.window.isVisible()
        minimized = self.window.isMinimized()
        attribute = Qt.WidgetAttribute.WA_ShowWithoutActivating
        previous = self.window.testAttribute(attribute)
        self._applying_pin = True
        try:
            self.window.setAttribute(attribute, True)
            self.window.setWindowFlag(flag, self.always_on_top)
            if visible:
                if minimized:
                    self.window.showMinimized()
                else:
                    self.window.show()
                self.ui.pet_flags_changed(self.instance_id)
        finally:
            try:
                self.window.setAttribute(attribute, previous)
            finally:
                self._applying_pin = False
        self.ui.pet_visibility_changed(self.instance_id)

    def effective_digit_shortcuts(self) -> Mapping[int, ActionKey]:
        return self.catalog.effective_digit_shortcuts(self.stable_form_id)

    def double_click_action(self) -> ActionKey | None:
        return self.catalog.double_click_action(self.stable_form_id)

    def effective_digit_shortcut_labels(self) -> tuple[tuple[int, str], ...]:
        return self.catalog.effective_digit_shortcut_labels(self.stable_form_id)

    def digit_input_available(self) -> bool:
        return (
            not self._shut_down
            and not self._visual_suspended
            and self._paused_idle_frame is None
            and self._pack_paused_timers is None
            and self.window.active_drag_press is None
            and self.behavior.mode not in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}
            and not self.host._pack_media_blocked(self.catalog.manifest_path)
        )

    def _digit_pressed(self, digit: int) -> None:
        if digit not in KEY_TO_ACTION:
            raise ValueError(f"unsupported digit: {digit}")
        if not self.digit_input_available():
            return
        action = self.effective_digit_shortcuts().get(digit)
        if action is not None:
            self.window.cancel_pending_click()
            self.trigger_action(action)

    @property
    def _alpha_cache(self) -> BodyAlphaCache:
        return self._presentation.alpha_cache

    def _refresh_hover_snapshot(self, cursor: QPoint | None = None) -> None:
        if cursor is not None and hasattr(self.host.hook, "set_input_snapshot"):
            self.host._publish_input_snapshot(cursor)
            return
        point = cursor if cursor is not None else self.host._cursor_position()
        changed = self._presentation.refresh_hover_snapshot(point)
        if changed and cursor is None:
            self.host._schedule_input_snapshot(point)

    def _alpha_bytes(self, frame: RenderedFrame) -> tuple[bytes, int]:
        return self._presentation.alpha_bytes(frame)

    @contextmanager
    def _recover_atlas_errors(self) -> Iterator[None]:
        try:
            yield
        except (DecodeBudgetBusy, DecodeBudgetExceeded):
            self._sync_animation_timer_pacing()
        except AtlasFrameError as error:
            self._pause_failed_playback(error)

    def _pause_failed_playback(self, error: AtlasFrameError) -> None:
        self.animation_timer.stop()
        self._cancel_playback_preload(resume_pacing=False)
        self.voice.release_media()
        now_ms = self._now_ms()
        self.host.logger.warning("Cannot play pet %s, atlas %s: %s", self.catalog.pet_id, error.atlas_id, error)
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
            cached = self.catalog.cached_rendered_frame(idle, 0, self._effects_quality())
            if cached is not None:
                frame = cached
            elif frame.identity != self.catalog.frame_request_key(idle, 0, self._effects_quality()):
                self.multiform.request_form(
                    self.catalog.default_form,
                    now_ms=now_ms,
                    hold_form=not self._settings.auto_form_switch_enabled,
                    switch_mode="instant",
                )
        self._paused_idle_frame = frame
        self.host._publish_input_snapshot()
        self._playback.start(self.catalog.idle_action_for(self._current_form()), now_ms)
        self._stop_action_audio()
        self._presentation.displayed_frame = None
        self._show_frame(frame)
        self.host.tray.show_message(
            PRODUCT_NAME,
            f"无法读取「{self.catalog.display_name}」的图集 {error.atlas_id}。"
            "已暂停播放，修复后可重新扫描宠物。",
        )

    def _animation_tick(self, *, surface_arrived: bool = False) -> None:
        self._tick_playback(self, surface_arrived)

    def _tick_playback(self, runtime, surface_arrived: bool) -> None:
        if (not self._in_playback_tick and not self._shut_down and not self._visual_suspended
                and self._dpr_refresh is None and self._paused_idle_frame is None
                and not self.host._pack_media_blocked(self.catalog.manifest_path)):
            if self._preparing_pose_serial == self._timeline_serial:
                # A nested Qt callback must not advance the very timeline
                # whose exact pose is still being prepared.
                self._sync_animation_timer_pacing()
                return
            if (self in self.host._reload_idles and self.behavior.mode is BehaviorMode.IDLE
                    and self._pending_transaction is None and self._playback.speaking_action is None
                    and self._fixed_look_degrees is None):
                self._sync_animation_timer_pacing()
                return
            motion_ms = None
            if self.wander_target is not None or self.behavior.current_action is not None:
                motion_ms = self._motion_time_ms()
            now = self._now_ms() if motion_ms is None else int(motion_ms)
            deadline = self._animation_deadline
            self._motion_only_tick = (not surface_arrived and self._motion_deadline is not None
                                      and deadline is not None and self._motion_deadline <= now < deadline)
            if not surface_arrived and not self._motion_only_tick and deadline is not None and deadline - now == 1:
                # Reconcile integer clock rounding only. A surface notification
                # samples the live media time, never a future motion deadline.
                now = deadline
            self._in_playback_tick = self._started
            try:
                with self._recover_atlas_errors(), self.window.presentation_tick():
                    if motion_ms is None:
                        self._playback.tick(runtime, now)
                    else:
                        self._playback.tick(runtime, now, motion_ms=motion_ms)
            finally:
                self._in_playback_tick = False
                self._motion_only_tick = False
            self._sync_animation_timer_pacing(now)

    def _sync_gaze_timer(self) -> None:
        if self._started and not self._visual_suspended and (self._settings.gaze_enabled or self.settings.hover_digits_enabled):
            if not self.gaze_timer.isActive():
                self.gaze_timer.start()
        else:
            self.gaze_timer.stop()

    def _sync_animation_timer_pacing(self, presented_at: int | None = None, *, speed_changed: bool = False) -> None:
        if self._visual_suspended:
            if (speed_changed and self._started and not self._shut_down
                    and self._paused_idle_frame is None and self._pending_transaction is None):
                self.window.retime_loop(self.timeline.action, self._playback.idle_clock(self))
            return
        if (not self._started or self._shut_down or self._paused_idle_frame is not None
                or self._dpr_refresh is not None
                or self.window.presentation_active
                or self.host._pack_media_blocked(self.catalog.manifest_path)
                or (self._pending_playback is not None and not self._pending_idle_active()
                    and self._playback._visible_speech is None)):
            return
        now = self._now_ms()
        if presented_at is None:
            reference = now
        else:
            reference = max(presented_at, self.timeline.started_ms)
        motion_samples = []
        delay = self._pending_idle_delay(reference) if self._pending_idle_active() else (
            self._playback.next_frame_delay_ms(self, reference, motion_samples=motion_samples)
        )
        if (speed_changed and self._pending_transaction is None
                and not self.window.retime_loop(self.timeline.action, self._playback.idle_clock(self))
                and self.window.playing_cached_idle(self.timeline.action)):
            # A different cached clip may still need a normal presentation.
            delay = 1
        self._animation_deadline = reference + delay
        wake = reference + min(delay, *motion_samples) if motion_samples else self._animation_deadline
        self._motion_deadline = wake if wake < self._animation_deadline else None
        minimum_delay = 4 if self._playback._visible_speech is not None else 1
        self.animation_timer.start_at_ms(wake, self._now_ms(), minimum_delay=minimum_delay)

    def _cap_to_native(self, action: ActionKey | None = None) -> bool:
        hardware = bool(getattr(self.window, "hardware_accelerated", False))
        if action is None:
            current = self.window.current_frame
            identity = current.action_identity if current is not None else ()
            action = self._pending_action or (identity[1] if len(identity) > 1 else None)
        if action is None:
            return hardware
        return self.catalog.caps_strip_surface(
            action, self._effective_scale_percent(), max(1.0, self.window.devicePixelRatioF()),
            hardware=hardware,
        )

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

    def _pending_wide_opening(self) -> bool:
        return self._pending_transaction is not None and self._pending_transaction.wide

    def _pending_grouped_opening(self) -> bool:
        return self._pending_transaction is not None and self._pending_transaction.grouped

    def _pending_video_opening(self) -> bool:
        return self._pending_transaction is not None and self._pending_transaction.video_opening

    def _pending_idle_active(self) -> bool:
        return self._pending_transaction is not None and self._outgoing_idle is not None

    def _pending_idle_delay(self, now_ms: int) -> int:
        outgoing = self._outgoing_idle
        if outgoing is None:
            return 16
        idle, started_ms, _ = outgoing
        spec = self.catalog.spec(idle)
        if (idle, started_ms) == (self.timeline.action, self.timeline.started_ms):
            elapsed = self._playback.adjusted_time(self, now_ms) - started_ms
            boundary = elapsed + spec.ms_until_next_frame(elapsed)
            return self._playback._delay_to_source_time(self, now_ms, boundary)
        return spec.ms_until_next_frame(now_ms - started_ms)

    def _render_pending_idle(self, now_ms: int) -> None:
        outgoing = self._outgoing_idle
        if outgoing is not None:
            idle, started_ms, ready_duration_ms = outgoing
            spec = self.catalog.spec(idle)
            if (idle, started_ms) == (self.timeline.action, self.timeline.started_ms):
                now_ms = self._playback.adjusted_time(self, now_ms)
            elapsed = max(0, now_ms - started_ms)
            if self._pending_video_opening():
                pose = self.window.buffered_video_pose(idle, spec.frame_index_at(elapsed), self._effects_quality())
                if pose is not None:
                    self._show_frame(pose, lookahead=False)
                return
            if not self._show_cached_pose(idle, spec.frame_index_at(elapsed)) and ready_duration_ms > 0:
                # Loop the ready prefix when the visible idle advances into a cold row.
                self._show_cached_pose(idle, spec.frame_index_at(elapsed % ready_duration_ms))

    def _cached_idle_duration(self, idle: ActionKey, scale: int, dpr: float, quality: str, cap: bool) -> int:
        catalog = self.catalog
        spec = catalog.spec(idle)
        ready = 0
        for index in range(min(spec.frame_count, 24)):
            cell = catalog.strip_surface_key(idle, index, quality)
            if (cell is None or self._preloader.cached_frame(cell, scale, dpr, cap_to_native=cap) is None) and (
                catalog.cached_rendered_frame(idle, index, quality) is None
            ):
                break
            ready += 1
        return spec.frame_start_ms(ready)

    def _release_strip_plan(self) -> None:
        self._wide_trim.stop()
        self._render_session.surface_cache.trim_spent_streams(frozenset())
        if self._opening_runway is not None:
            self._preloader.release_opening_reservation(self._opening_runway)
            self._opening_runway = None
        self._preloader.surface_cache.release_stream_plan(self._strip_plan)
        self._restore_wide_residents()

    def _protect_wide_return(self, idle: ActionKey, scale: int, dpr: float, quality: str) -> None:
        catalog = self.catalog
        dpr_key = round(dpr * 1000)
        idle_cap = self._cap_to_native(idle)
        prefix = catalog.opening_strip_cells(idle, quality, row_count=2)
        protected = []
        current = self.window.current_frame
        if current is not None:
            identity = current.identity
            if len(identity) == 5 and identity[0] == catalog.pet_id and identity[1] in catalog.action_ids:
                action = identity[1]
                cell = catalog.strip_surface_key(action, identity[3], identity[2])
                protected.append((cell or identity, scale, dpr_key, self._cap_to_native(action)))
        protected.extend((key, scale, dpr_key, idle_cap) for row in prefix.values() for key in row)
        self._wide_demotions = self._preloader.surface_cache.lend_resident_tail(self._wide_idle_plan, protected)

    def _restore_wide_residents(self) -> None:
        lent, self._wide_demotions = self._wide_demotions, None
        if lent is not None:
            self._preloader.surface_cache.restore_resident_tail(self._wide_idle_plan, lent)

    def _clear_strip_refill(self) -> None:
        self._refill_pending = None
        self._refill_denied = None
        self._strip_refill = None
        self._strip_playhead = None
        self._strip_occurrence = None
        self._strip_coverage = None

    def _reset_strip_selection(self) -> None:
        self._release_strip_plan()
        self._clear_strip_refill()
        self._outgoing_idle = None
        self._wide_rows_ready = False
        self._stream_request = self._covered_request = None
        self._retire_dpr_refresh()
        self._dpr_rejected_strip = None
        self._active_strip_action = None

    def _cancel_playback_preload(self, *, resume_pacing: bool = True, superseded: bool = False) -> None:
        self._pack_paused_opening = None
        pending, self._pending_transaction = self._pending_transaction, None
        if pending is not None and pending.video_opening:
            self.window.cancel_video_opening()
        self._playback_token += 1
        self._reset_strip_selection()
        self._click_prefix = None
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
                self._release_strip_plan()
                self._preloader.cancel_strip_work()
                if (overlay is None and self.catalog.is_wide_action(self._active_strip_action[0])
                        and self.catalog.definition(visual_action).role is ActionRole.IDLE):
                    self._wide_trim.start()
            self._active_strip_action = context
            self._clear_strip_refill()

    def _retire_wide_fallback(self, action: ActionKey, index: int) -> None:
        """Stop speculative strips when the same action has recovered on the GPU."""
        head = self._strip_playhead
        if (head is None or head[:2] != (self._playback_token, action) or index <= head[2] + 1
                or self._opening_runway is not None or not self.window.video_caught_up(action, index)):
            return
        # Preserve ready cells, pinned work, the return-to-idle reservation
        # and all sibling plans. A subsequent miss must be able to refill.
        self._clear_strip_refill()
        self._preloader.cancel_strip_work()
        self._preloader.surface_cache.release_stream_plan(self._strip_plan)

    def _trim_spent_wide_streams(self) -> None:
        if (self._shut_down or self._visual_suspended or self._pending_transaction is not None
                or self._dpr_refresh is not None or self._preview_scale_percent is not None
                or self._showcase_active or self._playback._preview_clip
                or self._active_strip_action != (self.catalog.idle_action_for(self._current_form()), None)):
            return
        # Mapped or looping animations can reuse their final cells at the start.
        actions = frozenset(
            action for action in self.catalog.action_ids
            if self.catalog.is_wide_action(action) and self.catalog.spec(action).loops == 1
            and self.catalog.definition(action).layers[0].frame_map is None
        )
        self._render_session.surface_cache.trim_spent_streams(actions)

    def _ready_surface(
        self, identity: object, scale: int, dpr: float, cap: bool, *, resident: bool = False,
        action: ActionKey | None = None,
    ) -> tuple[RenderedFrame, QImage, QImage | None] | None:
        target = (identity, scale, round(dpr * 1000), cap)
        if self._opening_surface is not None and self._opening_surface[0] == target:
            return self._opening_surface[1]
        try:
            return self._preloader.ready_frame(
                identity, scale, dpr, cap_to_native=cap, resident=resident,
                priority=self.catalog.resident_priority(action) if resident else 0,
                tag=(self._current_form(), self._effects_quality(), action) if resident else None,
            )
        except DecodeBudgetExceeded:
            # A terminal capacity denial is a cache miss for playback selection.
            return None

    def _present_opening(self, transaction: PlaybackTransaction, ready) -> None:
        # Hold the exact pixels across the callback, even if lookahead evicts their cache entry.
        serial = self._timeline_serial
        previous = self._opening_surface
        previous_native = self._opening_native
        if transaction.native_opening:
            self._opening_native = transaction.native_opening[0]
        if ready is not None:
            key = (transaction.opening_identity, *transaction.target[:3])
            self._opening_surface = key, ready
        if transaction.grouped:
            self._opening_runway = transaction
        try:
            with self.window.presentation_tick():
                self._playback.last_tick_ms = self._motion_time_ms()
                transaction.start()
        except BaseException:
            self._release_strip_plan()
            raise
        finally:
            self._opening_surface = previous
            self._opening_native = previous_native
        # Starting subtitles or audio after frame zero can cross the first
        # boundary. Schedule from the new timeline's origin so an overdue
        # wake samples the live media clock immediately.
        self._sync_animation_timer_pacing(self.timeline.started_ms if self._timeline_serial != serial else None)

    def _playback_binding(self) -> tuple[object, ...]:
        return self.pet_id, self.catalog, self.generation, self.pack_revision, self._playback

    def _prepare_live_pose(self, work: Callable[[], RenderedFrame]) -> RenderedFrame | None:
        """Resolve an exact pose for a synchronous caller while the GUI dispatches events."""
        session = self._render_session

        def target() -> tuple[object, ...]:
            return (self._playback_binding(), self._playback_token, self._timeline_serial,
                    self._current_form(), self.multiform.transition_overlay, self.behavior.mode,
                    self.behavior.gaze_degrees, self._playback.fixed_look_degrees, self._playback._visible_speech,
                    self._target_surface_parameters())

        previous = target()

        def load() -> RenderedFrame:
            with session.processing():
                return work()

        def current() -> bool:
            return (not self._shut_down and not self._visual_suspended and self._render_session is session
                    and previous == target() and self.host.instance_router.get(self.instance_id) is self
                    and self.host.render_resources.is_valid(session.revision)
                    and not self.host._pack_media_blocked(self.catalog.manifest_path))

        try:
            frame = self.host._startup_media(load)
        except PreloadCancelled:
            return None
        except Exception:
            if current():
                raise
            return None  # A superseded decode error cannot pause the replacement runtime.
        return frame if current() else None

    def _start_when_ready(
        self, action: ActionKey, owner: PlaybackOwner, start: Callable[[], None],
        *, overlay: tuple[str, str] | None = None, allow_video_opening: bool = True,
    ) -> None:
        """Reserve one playback owner until its exact opening pose is available."""
        catalog = self.catalog
        if (self._shut_down or self._visual_suspended or self._paused_idle_frame is not None
                or self.host._pack_media_blocked(catalog.manifest_path)):
            self._playback.abort_pending_playback(self, owner, settle=False)
            return
        previous = self._pending_transaction
        previous_idle = self._outgoing_idle
        previous_context = self._active_strip_action
        if previous is not None:
            if previous.video_opening:
                self.window.cancel_video_opening()
            self._preloader.cancel_opening()
        self._reset_strip_selection()
        self._active_strip_action = previous_context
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
        scale = self._effective_scale_percent()
        dpr = max(1.0, float(self.window.devicePixelRatioF()))
        cap = self._cap_to_native(visual)
        wide = self._started and overlay is None and catalog.is_wide_action(visual) and (
            catalog._simple_strip_layer(visual, quality) is not None
        )
        streaming = wide or (
            self._started and self._preview_scale_percent is None and catalog.streams_action(visual)
        )
        sized_opening = streaming or owner is PlaybackOwner.BASE
        resident = streaming and not wide and overlay is None and catalog.prefers_resident_surfaces(
            visual, scale, dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap,
        )
        cell = catalog.strip_surface_key(visual, 0, quality) if streaming else None
        grouped = wide or (
            streaming and overlay is None and not resident and catalog.needs_strip_prefix(visual, quality)
        )
        opening_identity = None
        ready = None
        if sized_opening:
            self._preloader.retarget(scale, dpr, cap_to_native=cap, preserve_alternate_cap=True)
            opening_identity = (cell if cell is not None and overlay is None else
                                catalog.frame_request_key(visual, 0, quality, overlay=overlay))
            if not grouped or not allow_video_opening:
                ready = self._ready_surface(opening_identity, scale, dpr, cap, resident=resident, action=visual)
                if ready is not None and not allow_video_opening:
                    grouped = False
        transaction = PlaybackTransaction(
            self._playback_token, catalog, owner, action, overlay, start, opening_identity,
            (scale, round(dpr * 1000), cap, quality), self.instance_id, self.pack_revision, self.generation, form,
            wide, grouped,
        )
        if self._started and ready is None and (grouped or streaming):
            idle = catalog.idle_action_for(form)
            if previous_idle is not None and previous_idle[0] == idle:
                self._outgoing_idle = previous_idle
            elif wide or self.timeline.action == idle:
                started = self.timeline.started_ms if self.timeline.action == idle else self._now_ms()
                duration = self._cached_idle_duration(idle, scale, dpr, quality, self._cap_to_native(idle))
                if duration or wide:
                    self._outgoing_idle = idle, started, duration
        if self._outgoing_idle is not None and self.window.playing_cached_idle(self._outgoing_idle[0]):
            # A timed-out opening releases the reader, but this idle still
            # advances independently. Never replace it with a short prefix.
            self._outgoing_idle = None
        if allow_video_opening and self._started and overlay is None and catalog.has_video and (grouped or streaming):
            video_claimed, video_pose = self.window.prepare_video_opening(visual, 0, quality)
            if video_claimed:
                # Keep only the live idle clock and its exact decoded lookahead.
                # On exhaustion, hold the last frame without a WebP prefix jump.
                if (video_pose is not None or not wide or self.timeline.action != idle
                        or not self.window.has_buffered_video(idle)):
                    self._outgoing_idle = None
                video_tx = replace(transaction, grouped=False, video_opening=True)
                if wide:
                    self._protect_wide_return(idle, scale, dpr, quality)
                else:
                    self._stop_action_audio()
                path = catalog.definition(visual).audio_path
                if path is not None:
                    try:
                        if self._action_has_dedicated_audio(visual):
                            self._audio_player.preload(path)
                    except Exception:
                        self.host.logger.exception("Could not warm opening audio for %s", visual)
                if video_pose is not None:
                    video_tx.native_opening.append(video_pose)
                    self._present_opening(video_tx, None)
                    return
                self._pending_transaction = video_tx
                action_clip = (not wide and owner is PlaybackOwner.MANUAL and opening_identity is not None
                               and catalog.definition(visual).role is ActionRole.INTERACTION)
                if action_clip:
                    QTimer.singleShot(95, self, partial(self._backup_video_opening, video_tx))
                QTimer.singleShot(185 if action_clip else 500, self, partial(self._expire_video_opening, video_tx))
                self._sync_animation_timer_pacing()
                return
        if self._outgoing_idle is not None and self.window.video_hw_active:
            # While idle is rendered via GPU video, only a short WebP prefix may be cached;
            # wrapping back to frame 0..7 causes a sudden pose jump before the next action opens.
            idle_action, idle_started, idle_ready_ms = self._outgoing_idle
            if idle_ready_ms > 0 and max(0, self._now_ms() - idle_started) >= idle_ready_ms:
                self._outgoing_idle = None
        if grouped:
            self._pending_transaction = transaction
            if wide:
                self._protect_wide_return(idle, scale, dpr, quality)
            else:
                self._stop_action_audio()
            row_count = 4 if wide else 2
            opening_rows = catalog.opening_strip_cells(visual, quality, row_count=row_count)
            cache = self._preloader.surface_cache
            if not wide or cache.max_bytes <= 448 * 1024**2:
                # Only shrink a low-memory wide or constrained non-wide opening after lending inactive residents.
                available = cache.available_planning_bytes(self._strip_plan)
                while row_count > 1 and sum(
                    self._wide_cell_bytes(visual, atlas, scale, dpr, quality, cap) * len(keys)
                    for (atlas, _), keys in opening_rows.items()
                ) > available:
                    row_count -= 1
                    opening_rows = catalog.opening_strip_cells(visual, quality, row_count=row_count)
            batches = [
                self._strip_row_request(visual, atlas, row, keys[0][4], scale, dpr, quality,
                                        resident=self._is_resident_prefix(visual, atlas, row, quality),
                                        opening=True, opening_cells=keys)
                for (atlas, row), keys in opening_rows.items()
            ]
            self._preloader.request_opening_strip_batches(batches, transaction, scale, dpr, cap_to_native=cap)
            if cell is None:
                self._preloader.request_frame(
                    opening_identity,
                    partial(catalog.preload_frame, visual, 0, quality, scale_percent=scale, screen_dpr=dpr,
                            cap_to_native=cap),
                    scale, dpr, urgent=True, cap_to_native=cap,
                )
                self._watch_stream_frame(opening_identity, scale, dpr, cap)
            path = catalog.definition(visual).audio_path
            if path is not None:
                try:
                    if self._action_has_dedicated_audio(visual):
                        self._audio_player.preload(path)
                except Exception:
                    self.host.logger.exception("Could not warm opening audio for %s", visual)
            QTimer.singleShot(0, self, partial(
                self._extend_opening_runway, transaction, visual, dpr, frozenset(opening_rows),
            ))
            self._sync_animation_timer_pacing()
            return
        if not sized_opening:
            if overlay is None:
                render = partial(catalog.rendered_frame, action, 0, quality)
                cached = catalog.cached_rendered_frame(action, 0, quality)
            else:
                render = partial(catalog.transition_frame, *overlay, 0, quality)
                cached = catalog.cached_transition_frame(*overlay, 0, quality)
            destination = None
            if overlay is not None and catalog.form_transition_effect.swap_frame > 0:
                destination = catalog.idle_action_for(overlay[1])
                if catalog.cached_rendered_frame(destination, 0, quality) is not None:
                    destination = None

            def prepare_native() -> RenderedFrame:
                if destination is not None:
                    catalog.rendered_frame(destination, 0, quality)
                return cached if cached is not None else render()

            if not needs_decode and cached is not None and destination is None:
                transaction.native_opening.append(cached)
                self._present_opening(transaction, None)
                return
            # A live manual opening stays reserved while the worker composes its exact pose.
            if (not needs_decode and not self._in_playback_tick
                    and (owner is not PlaybackOwner.MANUAL or not self._started)):
                self._pending_transaction = transaction
                self.animation_timer.stop()
                self._animation_deadline = None
                generation = self._preloader.generation
                try:
                    frame = self._prepare_live_pose(prepare_native)
                except BaseException:
                    if self._pending_transaction is transaction:
                        self._pending_transaction = None
                    raise
                if frame is None:
                    QTimer.singleShot(0, self, partial(
                        self._on_preload_finished, generation, transaction, PreloadCancelled("Opening pose changed"),
                    ))
                else:
                    transaction.native_opening.append(frame)
                    self._on_preload_finished(generation, transaction, None)
                return

            def decode() -> None:
                transaction.native_opening.append(prepare_native())

        if ready is not None:
            self._present_opening(transaction, ready)
            return
        self._pending_transaction = transaction
        if self._outgoing_idle is not None:
            self._sync_animation_timer_pacing()
        else:
            self.animation_timer.stop()
            self._animation_deadline = None
        self._stop_action_audio()
        if not sized_opening:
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

    def _watch_stream_frame(self, key: object, scale: int, dpr: float, cap: bool, *, covered: bool = False) -> None:
        self._stream_request = (key, scale, round(dpr * 1000), cap)
        self._covered_request = self._stream_request if covered else None
        self._preloader.watch_frame(key, scale, dpr, cap_to_native=cap)

    def _backup_video_opening(self, pending: PlaybackTransaction) -> None:
        if (self._pending_transaction is not pending or not pending.video_opening
                or self._shut_down or self._visual_suspended or self._preview_scale_percent is not None
                or self.catalog is not pending.catalog or self.generation != pending.generation
                or self._current_form() != pending.form or self.host._pack_media_blocked(self.catalog.manifest_path)
                or not self.window.is_video_opening_in_flight(pending.action, 0)):
            return
        self._request_speculative_opening(pending.action, object())

    def _expire_video_opening(self, pending: PlaybackTransaction) -> None:
        if self._pending_transaction is pending and pending.video_opening:
            self._on_video_frame_available(expired=True)

    def _on_video_frame_available(self, *, expired: bool = False) -> None:
        if self._settings.video_decode_mode == "webp_only":
            # A decoder change may evict individual motion sheets. Revisit
            # the list on return to video, keeping the ones still available.
            self._walk_recheck = True
        pending = self._pending_transaction
        if pending is not None and pending.video_opening:
            if (self._shut_down or self._visual_suspended or pending.token != self._playback_token
                    or pending.catalog is not self.catalog or pending.generation != self.generation
                    or pending.pack_revision != self.pack_revision
                    or pending.form != self._current_form()
                    or self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}):
                self._cancel_playback_preload()
                self._restore_behavior_timers()
                return
            quality = pending.target[3]
            action_clip = (not pending.wide and pending.owner is PlaybackOwner.MANUAL
                           and pending.opening_identity is not None
                           and self.catalog.definition(pending.action).role is ActionRole.INTERACTION)
            # The ready signal and timer can both be queued after a long UI turn.
            accept = not expired or (action_clip and self.window.is_video_opening_in_flight(pending.action, 0))
            pose = self.window.video_pose(pending.action, 0, quality, consume_opening=True) if accept else None
            if pose is not None:
                self._pending_transaction = None
                self._outgoing_idle = None
                pending.native_opening.append(pose)
                self._present_opening(pending, None)
                return
            if expired or not self.window.is_video_opening_in_flight(pending.action, 0):
                # Video opening failed or was disabled; seamlessly fall back to WebP opening.
                self._pending_transaction = None
                if expired and action_clip:
                    self.window.cancel_video_opening(keep_reader=True)
                else:
                    self.window.cancel_video_opening()
                with self._recover_atlas_errors():
                    self._start_when_ready(
                        pending.action, pending.owner, pending.start,
                        overlay=pending.overlay, allow_video_opening=False,
                    )
            return
        # Like a late WebP surface, sample the live action clock before displaying it.
        if self._stream_request is not None and self._pending_transaction is None:
            self._animation_tick(surface_arrived=True)

    def _on_stream_frame_ready(self, generation: int, key: object) -> None:
        if generation != self._preloader.generation or self._shut_down or self._visual_suspended:
            return
        refresh = self._dpr_refresh
        if refresh is not None and key == refresh.key:
            self._finish_dpr_refresh(refresh)
            return
        pending = self._pending_transaction
        if pending is not None and pending.grouped and self._wide_rows_ready and key == self._stream_request:
            self._on_preload_finished(generation, pending, None)
            return
        # A clocked loop already covers this deadline. Keep watching for
        # errors, but don't re-arm a ready notification for the same cell
        # while cache admission is still pending. The next tick samples it.
        if (key == self._stream_request and self._stream_request is not self._covered_request
                and pending is None and not self.window.presentation_active):
            # A late row can still paint its current pose before the following source deadline.
            self._animation_tick(surface_arrived=True)

    def _on_stream_frame_failed(self, generation: int, key: object, error: object) -> None:
        if self._shut_down or self._visual_suspended or generation != self._preloader.generation:
            return
        refresh = self._dpr_refresh
        if refresh is not None and key == refresh.key:
            if not self._finish_dpr_refresh(refresh):
                self._fail_dpr_refresh(refresh, error)
            return
        if key != self._stream_request:
            return
        if self._pending_transaction is not None and self._pending_transaction.grouped:
            self._on_preload_finished(generation, self._pending_transaction, error)
            return
        if isinstance(error, DecodeBudgetBusy):
            self._strip_coverage = None
            self._sync_animation_timer_pacing()
        elif isinstance(error, AtlasFrameError):
            self._pause_failed_playback(error)

    def _on_preload_finished(
        self, generation: int, payload: object, error: object
    ) -> None:
        pending = self._pending_transaction
        if (pending is None or payload is not pending or pending.token != self._playback_token
                or pending.instance_id != self.instance_id or pending.pack_revision != self.pack_revision
                or pending.catalog is not self.catalog or pending.generation != self.generation
                or pending.form != self._current_form() or self._shut_down or self._visual_suspended
                or self.host.instance_router.get(self.instance_id) is not self
                or not self.host.render_resources.is_valid(self.pack_revision)
                or self._paused_idle_frame is not None):
            return
        if pending.grouped:
            with self._recover_atlas_errors():
                self._complete_wide_opening(generation, pending, error)
            return
        if isinstance(error, DecodeBudgetBusy):
            def retry() -> None:
                if self._pending_transaction is pending and not self._shut_down:
                    self._start_when_ready(pending.action, pending.owner, pending.start, overlay=pending.overlay)

            QTimer.singleShot(16, self, retry)
            return
        self._pending_transaction = None
        self._outgoing_idle = None
        if self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}:
            self._playback.abort_pending_playback(self, pending.owner, settle=False)
            return
        with self._recover_atlas_errors():
            if isinstance(error, AtlasFrameError):
                raise error
            scale = self._effective_scale_percent()
            dpr = max(1.0, float(self.window.devicePixelRatioF()))
            cap = self._cap_to_native(pending.action)
            current_target = (scale, round(dpr * 1000), cap, self._effects_quality())
            if (pending.target != current_target
                    and (error is None or isinstance(error, PreloadCancelled))):
                self._start_when_ready(pending.action, pending.owner, pending.start, overlay=pending.overlay)
                return
            ready = None
            if error is None and generation == self._preloader.generation:
                if pending.opening_identity is not None:
                    ready = self._ready_surface(pending.opening_identity, scale, dpr, cap)
                if pending.native_opening or ready is not None:
                    self._present_opening(pending, ready)
                    return
            if error is not None and not isinstance(error, PreloadCancelled):
                self.host.logger.warning("Could not prepare opening frame for %s: %s", pending.action, error)
            self._playback.abort_pending_playback(self, pending.owner)
            self._sync_animation_timer_pacing()

    def _complete_wide_opening(self, generation: int, pending: PlaybackTransaction, error: object) -> None:
        current_target = self._target_surface_parameters(pending.action)
        if (pending.target != current_target or generation != self._preloader.generation
                or self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}):
            self._cancel_playback_preload()
            self._restore_behavior_timers()
            return
        if error is None and self._preloader.opening_ready(pending):
            self._wide_rows_ready = True
            scale, dpr_key, cap, _ = pending.target
            ready = self._ready_surface(pending.opening_identity, scale, dpr_key / 1000, cap)
            if ready is not None:
                self._pending_transaction = None
                self._outgoing_idle = None
                self._wide_rows_ready = False
                self._present_opening(pending, ready)
                return
            if self._stream_request is not None and self._stream_request[0] == pending.opening_identity:
                return  # A remapped transparent frame zero is prepared separately.
        if isinstance(error, OpeningBudgetExceeded) or not isinstance(error, PreloadCancelled):
            self.host.logger.warning("Could not prepare %sopening for %s: %s",
                                     "wide " if pending.wide else "", pending.action, error)
        self._cancel_playback_preload()
        self._restore_behavior_timers(retry_exit=isinstance(error, PreloadCancelled))

    def _extend_opening_runway(
        self, transaction: PlaybackTransaction, action: ActionKey, dpr: float,
        opening_rows: frozenset[tuple[str, int]],
    ) -> None:
        if (self._pending_transaction is transaction and self._target_surface_parameters(action) == transaction.target
                and self._preloader.has_opening_reservation(transaction)):
            scale, _, cap, quality = transaction.target
            self._queue_wide_horizon(action, 0, scale, dpr, quality, cap, None, preparing_rows=opening_rows)

    def _target_surface_parameters(self, action: ActionKey | None = None) -> tuple[int, int, bool, str]:
        return (self._effective_scale_percent(), round(max(1.0, self.window.devicePixelRatioF()) * 1000),
                self._cap_to_native(action), self._effects_quality())

    def _visual_playback_suspended(self) -> bool:
        return self._visual_suspended

    def _on_visual_visibility_changed(self, visible: bool) -> None:
        if self._shut_down:
            return
        if not self._applying_pin:
            self.ui.pet_visibility_changed(self.instance_id)
        if not self._started or self._visual_suspended == (not visible):
            return
        self._visual_suspended = not visible
        self.host._publish_input_snapshot()
        if not visible:
            self._walk_form = None
            if not self._applying_pin:
                self.voice.cancel_automatic()
            self.animation_timer.stop()
            self._animation_deadline = None
            self.gaze_timer.stop()
            self._cancel_playback_preload(resume_pacing=False)
            return
        self._sync_gaze_timer()
        QTimer.singleShot(0, self, self._resume_visible_playback)

    def _resume_visible_playback(self) -> None:
        if self._visual_suspended or self._shut_down:
            return
        displayed = self._presentation.displayed_frame
        if displayed is not None and displayed[2] != self._target_surface_parameters()[1]:
            self._on_device_pixel_ratio_changed()
        if self._failed_reload_context is not None:
            self._commit_displayed_form(self.window.current_frame)
        self._playback.last_tick_ms = self._motion_time_ms()
        self._animation_tick(surface_arrived=True)
        self._retry_form_track_restore(retry_exit=True)
        deadlines, self._hidden_deadlines = self._hidden_deadlines, set()
        if "wander" in deadlines:
            self._wander_timeout()
        if "autonomous" in deadlines:
            self._autonomous_timeout()
        self._restore_behavior_timers()

    def _restore_behavior_timers(self, *, retry_exit: bool = True) -> None:
        """Repair reservations released without settling, preserving live timers and motion."""
        if (not self._started or self._shut_down or self._visual_suspended
                or not self.window.isVisible() or self.window.isMinimized()
                or self.host.instance_router.get(self.instance_id) is not self
                or self._dpr_refresh is not None
                or self._pending_transaction is not None or self._paused_idle_frame is not None
                or self._pack_paused_timers is not None or self.host._pack_media_blocked(self.catalog.manifest_path)
                or self._showcase_active or self._fixed_look_degrees is not None
                or self.behavior.mode not in {BehaviorMode.IDLE, BehaviorMode.GAZE, BehaviorMode.WANDER}
                or self.behavior.current_action is not None or self.multiform.busy):
            return
        self._retry_form_track_restore(retry_exit=retry_exit)
        if self._pending_transaction is not None or self.multiform.busy:
            return
        if not self.wander_timer.isActive() and self.wander_target is None:
            self._schedule_wander()
        if not self.autonomous_timer.isActive():
            self._schedule_autonomous()

    def _on_device_pixel_ratio_changed(self) -> None:
        if self._shut_down or self._visual_suspended or self.host._pack_media_blocked(self.catalog.manifest_path):
            return
        previous = self.window.current_frame
        if (previous is not None and self._pending_transaction is None and self._dpr_refresh is None
                and self.window.video_hw_active and not self.window.video_pending
                and len(previous.identity) == 5 and previous.identity[0] == self.catalog.pet_id
                and previous.identity[1] in self.catalog.action_ids):
            _, action, quality, index, _ = previous.identity
            # video_pose only returns the exact cell with a usable input mask.
            pose = self.window.video_pose(action, index, quality)
            if pose is not None:
                self._show_frame(pose, lookahead=False)
                return
        self._cancel_playback_preload(resume_pacing=False)
        if previous is None:
            self._sync_animation_timer_pacing()
            self._restore_behavior_timers()
            return
        scale, dpr_key, cap, _ = self._target_surface_parameters()
        dpr = dpr_key / 1000
        catalog = self.catalog
        identity = previous.identity
        key = identity
        canonical = None
        wide_cell = None
        if len(identity) == 7 and identity[:2] == (catalog.pet_id, "formTransitionEffect"):
            _, _, from_form, to_form, action, index, quality = identity
            render = partial(catalog.preload_frame, action, index, quality, overlay=(from_form, to_form))
        elif len(identity) >= 5 and identity[0] == catalog.pet_id and identity[1] in catalog.action_ids:
            _, action, quality, index, *_ = identity
            cell = catalog.strip_surface_key(action, index, quality)
            if cell is not None:
                if catalog.is_wide_action(action):
                    wide_cell = cell
                if wide_cell is not None or self._preloader.cached_frame(cell, scale, dpr, cap_to_native=cap):
                    key = cell
                    canonical = action, index, quality
            render = partial(catalog.preload_frame, action, index, quality, scale_percent=scale, screen_dpr=dpr,
                             cap_to_native=cap)
        else:
            # Cleanup and gaze frames can be rescaled from their already displayed image.
            render = lambda: previous
        self.animation_timer.stop()
        self._animation_deadline = None
        self._preloader.retarget(scale, dpr, cap_to_native=cap)
        refresh = _DprRefresh(
            self._playback_token, (key, scale, dpr_key, cap), self.pack_revision, previous,
            self._preloader.generation, self._preloader.surface_cache.epoch, canonical,
        )
        self._dpr_refresh = refresh
        if self._finish_dpr_refresh(refresh):
            return
        self._dpr_timeout.start()
        self._preloader.watch_frame(key, scale, dpr, cap_to_native=cap, retain_for=refresh)
        if wide_cell is not None:
            _, _, atlas, row, col, _ = wide_cell
            self._request_strip_row(action, atlas, row, col, scale, dpr, quality, resident=False, urgent=True)
        else:
            self._preloader.request_frame(key, render, scale, dpr, urgent=True, cap_to_native=cap)

    def _retire_dpr_refresh(self) -> None:
        refresh, self._dpr_refresh = self._dpr_refresh, None
        if refresh is not None:
            self._dpr_timeout.stop()
            self._preloader.take_watched_frame(refresh, refresh.key, cancel=True)

    def _expire_dpr_refresh(self) -> None:
        # One last probe covers a dropped signal or an externally filled cache.
        refresh = self._dpr_refresh
        if refresh is not None and not self._finish_dpr_refresh(refresh):
            self._retire_dpr_refresh()
            self._sync_animation_timer_pacing()
            self._restore_behavior_timers()

    def _fail_dpr_refresh(self, refresh: _DprRefresh, error: object) -> None:
        self._retire_dpr_refresh()
        # A failed strip can record errors for other cells of the same row.
        # Discard that refresh's work before ordinary playback resumes.
        self._preloader.cancel()
        if isinstance(error, DecodeBudgetExceeded) and refresh.canonical is not None:
            action, _, quality = refresh.canonical
            self._dpr_rejected_strip = (action, *refresh.key[1:], quality)
        if not isinstance(error, PreloadCancelled):
            self.host.logger.warning(
                "Could not prepare a frame at the new display scale (%s): %s", type(error).__name__, error,
            )
        self._sync_animation_timer_pacing()
        self._restore_behavior_timers()

    def _finish_dpr_refresh(self, refresh: _DprRefresh) -> bool:
        key, scale, dpr_key, cap = refresh.key
        if self._dpr_refresh is not refresh:
            return False
        if (refresh.token != self._playback_token or refresh.revision != self.pack_revision
                or refresh.generation != self._preloader.generation
                or refresh.epoch != self._preloader.surface_cache.epoch
                or self.window.current_frame is not refresh.previous
                or (scale, dpr_key, cap) != self._target_surface_parameters()[:3]):
            self._retire_dpr_refresh()
            self._sync_animation_timer_pacing()
            self._restore_behavior_timers()
            return True
        try:
            ready = self._preloader.take_watched_frame(refresh, refresh.key)
            if ready is None:
                ready = self._preloader.ready_frame(key, scale, dpr_key / 1000, cap_to_native=cap)
        except Exception as error:
            # ready_frame re-raises errors reported by the decode worker.
            self._fail_dpr_refresh(refresh, error)
            return True
        if ready is None:
            return False
        self._retire_dpr_refresh()
        self._presentation.displayed_frame = None
        with self.window.presentation_tick():
            if refresh.canonical is not None:
                self._show_ready_strip(*refresh.canonical, ready)
            else:
                frame, surface, mask = ready
                self._show_frame(frame, prescaled=surface, prescaled_mask=mask, lookahead=False)
        self._sync_animation_timer_pacing()
        self._restore_behavior_timers()
        return True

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
        if (not self._visual_suspended and self._dpr_refresh is None and self._paused_idle_frame is None
                and not self.host._pack_media_blocked(self.catalog.manifest_path)):
            with self._recover_atlas_errors():
                cursor = self.host._poll_input_cursor()
                self._playback.gaze_tick(self, cursor, self.host._cursor_angle)

    def _render_base(self, now_ms: int) -> None:
        self._playback.render_base(self, now_ms)

    def _render_current_frame(self) -> None:
        if (self._visual_suspended or self._dpr_refresh is not None
                or self.host._pack_media_blocked(self.catalog.manifest_path)):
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
        return self.scale_percent

    def preview_scale(self, percent: int) -> None:
        """Live-preview a pet scale while dragging a slider without rebuilding UI or saving."""
        clamped = clamp_scale_percent(int(percent))
        if self._shut_down:
            return
        retarget = self._started and (self._preview_scale_percent is None or self._dpr_refresh is not None)
        if self._started and not retarget and self._preview_timer.isActive():
            self._queued_scale = clamped
            return
        self._queued_scale = None
        if self._preview_scale_percent == clamped:
            return
        if retarget:
            self._cancel_playback_preload(resume_pacing=False)
        if self._preview_scale_percent is None:
            self._preview_scale_anchor = self.window.global_anchor()
            self._preview_body_rect = self.window.body_global_rect()
        self._preview_scale_percent = clamped
        if self._started:
            self._preview_timer.start(self._display_interval_ms())
        self._rescale_current_frame()
        if retarget:
            self._sync_animation_timer_pacing()
            self._restore_behavior_timers()
        try:
            area = self._current_screen_area()
            position = clamp_position(self._pet_position(), self._pet_size(), area)
            self._move_window(position)
        except RuntimeError:
            pass

    def _flush_scale_preview(self) -> None:
        scale, self._queued_scale = self._queued_scale, None
        if scale is not None and self._preview_scale_percent is not None and not self._visual_suspended:
            self.preview_scale(scale)

    def clear_scale_preview(self) -> None:
        if self._preview_scale_percent is None:
            return
        if self._started:
            self._cancel_playback_preload(resume_pacing=False)
        self._preview_scale_percent = None
        anchor, self._preview_scale_anchor = self._preview_scale_anchor, None
        dpr = max(1.0, float(self.window.devicePixelRatioF()))
        self._preloader.retarget(self.scale_percent, dpr, cap_to_native=self._cap_to_native())
        self._rescale_current_frame(async_rehydrate=self._started)
        self._sync_animation_timer_pacing()
        self._restore_behavior_timers()
        if anchor is not None:
            self.window.move_anchor(anchor)
            self._refresh_hover_snapshot()
            self.ui.reanchor_popover(self.instance_id)

    def _rescale_current_frame(self, *, async_rehydrate: bool = False) -> None:
        if self._preview_scale_percent is None:
            self._queued_scale = None
            self._preview_timer.stop()
        frame = self.window.current_frame
        if frame is None or self.host._pack_media_blocked(self.catalog.manifest_path):
            return
        with self._recover_atlas_errors():
            self._presentation.displayed_frame = None
            if (async_rehydrate and self._preview_scale_percent is None and self.window.scale_preview_active
                    and self._paused_idle_frame is None and not self._visual_suspended):
                # Commit the requested geometry now. Reuse the generation-checked
                # display-scale worker for the final smooth image and alpha mask.
                self._presentation.show_frame(frame, self.scale_percent, preview=True)
                self._refresh_hover_snapshot()
                self._on_device_pixel_ratio_changed()
                return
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
        lookahead: bool = True,
    ) -> None:
        if self._visual_suspended:
            return
        previous = self._presentation.displayed_frame
        self._presentation.show_frame(
            frame, self._effective_scale_percent(),
            preview=self._preview_scale_percent is not None, prescaled=prescaled, prescaled_mask=prescaled_mask,
        )
        # An identical pose can just have changed from a showcase preview to a stable form.
        self._commit_displayed_form(frame)
        if previous == self._presentation.displayed_frame:
            return
        self._refresh_hover_snapshot()
        if lookahead:
            self._schedule_row_lookahead(frame)

    def _commit_displayed_form(self, frame: RenderedFrame | None) -> None:
        if (frame is None or self._shut_down or self._visual_suspended or self.window.body_press_active
                or self._pending_transaction is not None
                or self.multiform.playing_form_switch or self._showcase_active
                or self._playback._preview_clip or self._restoring_form):
            return
        form = self.stable_form_id
        if self._paused_idle_frame is not None:
            # Hiding discards the window's presentation callback. A failed reload
            # has no animation tick to register it again.
            displayed = self.window.current_frame
            if (self._failed_reload_context == (self.pet_id, form, self.generation)
                    and displayed is not None and displayed.identity == frame.identity == self._paused_idle_frame.identity):
                self.publish_committed_context()
            return
        record = self._settings.instances.get(self.instance_id)
        persist = (record is not None and record.pet_id == self.pet_id and self.deferred_pet_id is None
                   and (record.form_id or self.catalog.default_form) != form)
        if (not persist and not self._deferred_showcase_music
                and self.committed_context == (self.pet_id, form, self.generation)):
            return
        identity = frame.action_identity
        if (self.host.instance_router.get(self.instance_id) is not self
                or not self.host.render_resources.is_valid(self.pack_revision)
                or self.window.current_frame is None or self.window.current_frame.identity != frame.identity
                or len(identity) < 2 or identity[0] != self.catalog.pet_id
                or identity[1] == "formTransitionEffect" or self.catalog.is_form_transition_action(identity[1])):
            return
        owners = self.catalog.forms_for_action(identity[1])
        if owners and form not in owners:
            return
        if not self.window.frame_presented:
            # Setting the surface and scheduling a repaint do not establish what was shown.
            self._after_frame_presented(partial(self._commit_displayed_form, frame))
            return
        if persist:
            self.host.update_instance_settings(self.instance_id, form_id=form)
        self.publish_committed_context()
        if self._deferred_showcase_music:
            self._sync_form_music()

    def _show_ready_strip(self, action: ActionKey, index: int, quality: str, ready, *, idle_clock=None) -> None:
        frame, scaled, mask = ready
        if frame.identity[1:4] != (action, quality, index) or self.catalog.definition(action).mirror_of is not None:
            frame = self.catalog.make_strip_rendered_frame(action, index, quality, scaled)
        if mask is not None and frame.mirrored:
            mask = mask.flipped(Qt.Orientation.Horizontal)
        if idle_clock is not None and mask is None and self.window.prepare_idle_strip(frame, scaled, idle_clock):
            return
        self._show_frame(frame, prescaled=scaled, prescaled_mask=mask, lookahead=False)

    def _show_cached_pose(
        self, action: ActionKey, index: int, *, overlay: tuple[str, str] | None = None,
    ) -> bool:
        """Present a ready pose without changing the decoder's playback context."""
        catalog = self.catalog
        visual = catalog.form_transition_effect.action if overlay is not None else action
        scale, dpr_key, cap, quality = self._target_surface_parameters(visual)
        identity = catalog.frame_request_key(visual, index, quality, overlay=overlay)
        if self._presentation.displayed_frame == (identity, scale, dpr_key):
            self._commit_displayed_form(self.window.current_frame)
            return True
        cell = catalog.strip_surface_key(visual, index, quality) if overlay is None else None
        key = cell if cell is not None else identity
        target = (key, scale, dpr_key, cap)
        if self._opening_surface is not None and self._opening_surface[0] == target:
            ready = self._opening_surface[1]
        else:
            ready = self._preloader.cached_frame(key, scale, dpr_key / 1000, cap_to_native=cap)
        if ready is not None:
            if cell is None:
                frame, scaled, mask = ready
                self._show_frame(frame, prescaled=scaled, prescaled_mask=mask, lookahead=False)
            else:
                self._show_ready_strip(visual, index, quality, ready)
            return True
        if overlay is None and not catalog.is_wide_action(visual):
            frame = catalog.cached_rendered_frame(visual, index, quality)
            if frame is not None:
                self._show_frame(frame, lookahead=False)
                return True
        return False

    def _strip_playback_occurrence(
        self, action: ActionKey, scale: int, dpr_key: int, cap: bool, quality: str, loop: bool | None,
    ) -> tuple[object, ...]:
        spec = self.catalog.spec(action)
        cycle = 0
        if loop is not False and spec.loops != 1:
            elapsed = max(0, self._adjusted_animation_time(self._now_ms()) - self.timeline.started_ms)
            cycle = elapsed // spec.cycle_ms
            if spec.loops is not None:
                cycle = min(cycle, spec.loops - 1)
        return (self._playback_token, self.pack_revision, self.generation, self._current_form(),
                self._timeline_serial, self.behavior.mode, self._playback._visible_speech, action,
                scale, dpr_key, cap, quality, loop, cycle)

    def _present_stream_fallback(
        self, occurrence: tuple[object, ...], action: ActionKey, target: int,
        scale: int, dpr: float, cap: bool, quality: str,
    ) -> None:
        if self.catalog.has_video and self.window.video_pending:
            # A stale fallback would retarget the sequential reader behind the playhead.
            return
        previous = self._strip_occurrence
        if previous is None or previous[0] != occurrence:
            return
        floor = max(0, target - 2, previous[1] + 1)
        for index in range(target - 1, floor - 1, -1):
            cell = self.catalog.strip_surface_key(action, index, quality)
            key = cell if cell is not None else self.catalog.frame_request_key(action, index, quality)
            ready = self._preloader.cached_frame(key, scale, dpr, cap_to_native=cap)
            if ready is not None:
                if cell is not None:
                    self._show_ready_strip(action, index, quality, ready)
                else:
                    frame, surface, mask = ready
                    self._show_frame(frame, prescaled=surface, prescaled_mask=mask, lookahead=False)
                self._strip_occurrence = occurrence, index
                self._fallback_presentation_count += 1
                return

    def _defer_strip_refill(
        self, coverage: tuple[object, ...], action: ActionKey, index: int, scale: int, dpr: float, quality: str,
        *, overlay: tuple[str, str] | None, loop: bool | None, resident: bool, composite: bool = False,
    ) -> None:
        if coverage == self._strip_coverage or coverage == self._refill_pending:
            return
        if (self._refill_denied is not None and self._refill_denied[0] == coverage
                and self._preloader.surface_cache.available_planning_bytes(self._strip_plan) <= self._refill_denied[1]):
            return
        self._strip_coverage = None
        self._refill_denied = None
        self._refill_pending = coverage
        token, catalog, context = self._playback_token, self.catalog, self._active_strip_action
        generation = self.generation, self._preloader.generation
        cap = self._cap_to_native(action)

        def refill(attempt: int = 0) -> None:
            if self._refill_pending is not coverage:
                return
            if (token != self._playback_token or catalog is not self.catalog or context != self._active_strip_action
                    or generation != (self.generation, self._preloader.generation)
                    or self._visual_suspended or self._shut_down or self._pending_transaction is not None
                    or (scale, round(dpr * 1000), cap, quality) != self._target_surface_parameters(action)):
                self._refill_pending = None
                return
            accepted = True
            presentation_deferred = False
            if self.window.presentation_active:
                accepted = False
                presentation_deferred = True
            elif composite:
                self._queue_composite_horizon(action, index, scale, dpr, quality, overlay=overlay, loop=loop,
                                              resident=resident)
            elif overlay is None:
                accepted = self._queue_strip_batches(action, index, scale, dpr, quality, loop=loop, resident=resident)
            else:
                accepted = self._queue_transition_batches(*overlay, index, scale, dpr, quality)
            if self._refill_pending is not coverage:
                return
            if accepted is False and attempt < 3:
                QTimer.singleShot(16 << attempt, self, partial(refill, attempt + 1))
                return
            self._refill_pending = None
            if accepted is not False:
                self._strip_coverage = coverage
            elif not presentation_deferred:
                self._refill_denied = coverage, self._preloader.surface_cache.available_planning_bytes(self._strip_plan)

        self._strip_refill = refill
        if not self.window.presentation_active and not catalog.is_wide_action(action):
            # A legacy direct renderer has already committed the frame.
            self._run_strip_refill()
            return
        if not self._strip_refill_posted:
            self._strip_refill_posted = True
            QTimer.singleShot(0, self, self._run_strip_refill)

    def _run_strip_refill(self) -> None:
        self._strip_refill_posted = False
        refill, self._strip_refill = self._strip_refill, None
        if refill is not None:
            with self._recover_atlas_errors():
                refill()

    def _show_action_frame(
        self, action: ActionKey, index: int, *, overlay: tuple[str, str] | None = None,
        loop: bool | None = None, synchronous: bool = False,
    ) -> bool:
        """Return whether the requested pose is on screen, including a held source frame."""
        if self._visual_suspended or self._dpr_refresh is not None:
            return False
        synchronous = synchronous and not self._in_playback_tick
        catalog = self.catalog
        quality = self._effects_quality()
        visual_action = catalog.form_transition_effect.action if overlay is not None else action
        if self._motion_only_tick and overlay is None and not synchronous:
            displayed = self._presentation.displayed_frame
            if displayed is not None and displayed[0] == catalog.frame_request_key(action, index, quality):
                return True
        self._stream_request = self._covered_request = None
        idle_clock = None
        # With wandering enabled the base mode stays WANDER between trips.
        # A planned target hands the window back to the movement timeline.
        if (loop is True and overlay is None and self._in_playback_tick
                and self.behavior.mode in (BehaviorMode.IDLE, BehaviorMode.WANDER) and self.wander_target is None
                and self._preview_scale_percent is None and self._pending_transaction is None
                and self.timeline.action == action and not self._playback._preview_clip
                and not self._showcase_active and self._opening_surface is None and self.window.hardware_accelerated):
            idle_clock = self._playback.idle_clock(self)
            if (idle_clock is not None and catalog.has_video
                    and self.window.wait_for_idle_video(action, index, quality, idle_clock)):
                return True
        if overlay is None and catalog.has_video and self._opening_surface is None:
            manual = (
                self._in_playback_tick and self.behavior.mode is BehaviorMode.MANUAL_ACTION
                and self._preview_scale_percent is None and self._pending_transaction is None
                and not self._playback._preview_clip and not self._showcase_active
            )
            if (self._in_playback_tick and self.behavior.mode is BehaviorMode.WANDER
                    and self._motion.phase in ("takeoff", "travel", "land") and self.wander_target is not None
                    and self._preview_scale_percent is None and self._pending_transaction is None
                    and not self._playback._preview_clip and not self._showcase_active
                    and not synchronous and self.timeline.action == action
                    and self.window.hardware_accelerated):
                idle_clock = self._playback.idle_clock(self)
            if (synchronous and index == 0 and self._opening_native is not None and self._handling_click_action
                    and self.behavior.mode is BehaviorMode.MANUAL_ACTION and self.window.hardware_accelerated
                    and not catalog.is_wide_action(action) and catalog.definition(action).role is ActionRole.INTERACTION):
                idle_clock = self.window.confirmed_click_clock(action, quality, self._playback.speed_multiplier(self))
            manual_wide = manual and catalog.is_wide_action(action)
            if (manual and loop is False and not manual_wide and self.window.hardware_accelerated
                    and self.behavior.current_action == self.timeline.action == action
                    and catalog.definition(action).role is ActionRole.INTERACTION and index >= 1):
                idle_clock = self._playback.idle_clock(self)
            if manual and (manual_wide or loop is False):
                remaining = catalog.spec(action).frame_count - index
                if 1 <= remaining <= 4:
                    self.window.prepare_idle_return(action, index, catalog.idle_action_for(self._current_form()))
                elif (manual_wide and 4 < remaining <= 48 and self._idle_standby_serial != self._timeline_serial
                      and self.window.video_hw_active):
                    self._idle_standby_serial = self._timeline_serial
                    self._prepare_idle_standby(action, quality)
            samples = _WIDE_VIDEO_SAMPLES.get(self._settings.animation_speed, 0) if manual_wide else 0
            pose = self.window.video_pose(action, index, quality, wide_window=samples, idle_clock=idle_clock)
            if pose is not None:
                # The current GPU pose needs no WebP surface of its own.
                self._set_strip_context(action, None)
                if manual_wide and remaining > 48 and self._strip_playhead is not None:
                    self._retire_wide_fallback(action, index)
                self._show_frame(pose, lookahead=False)
                if (idle_clock is not None and catalog.pack_tier == "uhd" and self._walk_due <= monotonic()
                        and catalog.definition(action).role is ActionRole.IDLE and self.window.playing_cached_idle(action)):
                    self._warm_walk_row()
                if (self._in_playback_tick and self._preview_scale_percent is None
                        and self._pending_transaction is None and not self._playback._preview_clip
                        and not self._showcase_active and self.catalog is catalog and catalog.pack_tier == "uhd"
                        and catalog.definition(action).role is ActionRole.IDLE
                        and (next_index := self.window.take_idle_fallback(action, index)) is not None):
                    self._prime_idle_gap(action, next_index, quality)
                return True
            pending = not synchronous and self.window.is_video_pending_for(action, index)
            if pending or (not synchronous and self._walk_form is not None and not self._walk_recheck
                           and catalog.definition(action).role is ActionRole.MOVE
                           and self.window.is_decoding_pose(action, index)):
                # Wait for the in-flight GPU frame (~0.5 ms) instead of triggering a
                # multi-hundred-MB WebP strip refill storm.
                scale = self._effective_scale_percent()
                dpr = max(1.0, float(self.window.devicePixelRatioF()))
                cap = self._cap_to_native(visual_action)
                # The first idle row and past fallback rows can already be
                # resident. Bridge a late sample without a cold read or a
                # change to the decoder's fallback deadline.
                if (self._preview_scale_percent is None and self._pending_transaction is None
                        and catalog.definition(action).role in (ActionRole.IDLE, ActionRole.MOVE)
                        and self.window.can_show_cached_idle(action, quality)):
                    cell = catalog.strip_surface_key(action, index, quality)
                    ready = None if cell is None else self._preloader.cached_frame(
                        cell, scale, dpr, cap_to_native=cap,
                    )
                    if ready is not None:
                        self._set_strip_context(action, None)
                        self._show_ready_strip(action, index, quality, ready)
                        return True
                if pending:
                    self._stream_request = (
                        catalog.frame_request_key(action, index, quality), scale, round(dpr * 1000), cap,
                    )
                    return False
        wide = (self._started and overlay is None and catalog.is_wide_action(visual_action)
                and catalog._simple_strip_layer(visual_action, quality) is not None)
        if self._started and (wide or catalog.streams_action(visual_action)):
            if wide or self._preview_scale_percent is None:
                scale = self._effective_scale_percent()
                dpr = max(1.0, float(self.window.devicePixelRatioF()))
                cap = self._cap_to_native(visual_action)
                dpr_key = round(dpr * 1000)
                if wide and self._dpr_rejected_strip == (visual_action, scale, dpr_key, cap, quality):
                    return False
                current_form = self._current_form()
                self._sync_resident_form(current_form)
                self._set_strip_context(visual_action, overlay)
                cell = catalog.strip_surface_key(visual_action, index, quality)
                simple_strip = overlay is None and cell is not None
                batch_transition = overlay is not None and cell is not None and catalog.can_batch_transition(quality)
                resident = (
                    overlay is None
                    and not wide
                    and catalog.prefers_resident_surfaces(
                        visual_action, scale, dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap
                    )
                )
                if simple_strip or batch_transition:
                    if simple_strip and wide:
                        self._strip_playhead = self._playback_token, visual_action, index
                    display_key = catalog.frame_request_key(visual_action, index, quality, overlay=overlay)
                    key = cell if simple_strip else display_key
                    displayed = self._presentation.displayed_frame == (display_key, scale, dpr_key)
                    ready = None if not wide or synchronous else self._preloader.cached_frame(
                        key, scale, dpr, cap_to_native=cap,
                    )
                    if ready is None and not displayed:
                        ready = self._ready_surface(key, scale, dpr, cap, resident=resident, action=visual_action)
                    coverage = (self._active_strip_action, quality, cell[2:4], scale, dpr_key, cap, loop, resident)
                    occurrence = (
                        self._strip_playback_occurrence(visual_action, scale, dpr_key, cap, quality, loop)
                        if simple_strip else None
                    )
                    if displayed:
                        self._commit_displayed_form(self.window.current_frame)
                        if occurrence is not None:
                            self._strip_occurrence = occurrence, index
                        self._defer_strip_refill(coverage, visual_action, index, scale, dpr, quality, overlay=overlay,
                                                 loop=loop, resident=resident)
                        return True
                    if ready is not None:
                        if simple_strip:
                            self._show_ready_strip(visual_action, index, quality, ready, idle_clock=idle_clock)
                            self._strip_occurrence = occurrence, index
                        else:
                            frame, scaled, mask = ready
                            self._show_frame(frame, prescaled=scaled, prescaled_mask=mask)
                        self._defer_strip_refill(coverage, visual_action, index, scale, dpr, quality, overlay=overlay,
                                                 loop=loop, resident=resident)
                        return True
                    if not synchronous or wide:
                        covered = idle_clock is not None and self.window.covers_idle(visual_action, quality, idle_clock)
                        self._watch_stream_frame(key, scale, dpr, cap, covered=covered)
                        if occurrence is not None and not synchronous and not covered:
                            self._present_stream_fallback(occurrence, visual_action, index, scale, dpr, cap, quality)
                        self._defer_strip_refill(coverage, visual_action, index, scale, dpr, quality, overlay=overlay,
                                                 loop=loop, resident=resident)
                        return False
                elif wide:
                    # A remapped body can author a transparent pose with no strip cell.
                    key = catalog.frame_request_key(visual_action, index, quality)
                    ready = self._ready_surface(key, scale, dpr, cap)
                    occurrence = self._strip_playback_occurrence(visual_action, scale, dpr_key, cap, quality, loop)
                    if ready is None:
                        self._watch_stream_frame(key, scale, dpr, cap)
                        self._preloader.request_frame(
                            key, partial(catalog.preload_frame, visual_action, index, quality),
                            scale, dpr, urgent=True, cap_to_native=cap,
                        )
                        if not synchronous:
                            self._present_stream_fallback(occurrence, visual_action, index, scale, dpr, cap, quality)
                    else:
                        frame, scaled, mask = ready
                        self._show_frame(frame, prescaled=scaled, prescaled_mask=mask, lookahead=False)
                        self._strip_occurrence = occurrence, index
                    coverage = (self._active_strip_action, quality, index, scale, dpr_key, cap, loop, False)
                    self._defer_strip_refill(coverage, visual_action, index, scale, dpr, quality, overlay=None,
                                             loop=loop, resident=False)
                    return ready is not None
                else:
                    key = catalog.frame_request_key(visual_action, index, quality, overlay=overlay)
                    ready = self._ready_surface(key, scale, dpr, cap, resident=resident, action=visual_action)
                    displayed = self._presentation.displayed_frame == (key, scale, dpr_key)
                    if overlay is None:
                        occurrence = self._strip_playback_occurrence(visual_action, scale, dpr_key, cap, quality, loop)
                    if ready is not None:
                        frame, scaled, mask = ready
                        self._show_frame(frame, prescaled=scaled, prescaled_mask=mask)
                    elif displayed:
                        self._commit_displayed_form(self.window.current_frame)
                    elif not synchronous:
                        self._watch_stream_frame(key, scale, dpr, cap)
                        self._request_composite_pose(visual_action, index, key, scale, dpr, quality,
                                                     overlay=overlay, resident=resident, urgent=True)
                        if overlay is None:
                            self._present_stream_fallback(occurrence, visual_action, index, scale, dpr, cap, quality)
                    body = next(layer for layer in catalog.definition(visual_action).layers if layer.hit_test)
                    local_index = index if body.frame_map is None else body.frame_map[index]
                    boundary = index
                    if local_index is not None:
                        row, col = catalog._cell_coordinates(body, local_index)
                        boundary = (body.atlas_id, row, col // 8)
                    coverage = (self._active_strip_action, quality, ("composite", boundary),
                                scale, dpr_key, cap, loop, resident)
                    self._defer_strip_refill(coverage, visual_action, index, scale, dpr, quality, overlay=overlay,
                                             loop=loop, resident=resident, composite=True)
                    if displayed or ready is not None:
                        if overlay is None:
                            self._strip_occurrence = occurrence, index
                        return True
            if not synchronous or wide:
                return False
        identity = catalog.frame_request_key(visual_action, index, quality, overlay=overlay)
        frame = self._opening_native
        if frame is None or frame.identity != identity:
            if overlay is None:
                render = partial(catalog.rendered_frame, action, index, quality)
                frame = catalog.cached_rendered_frame(action, index, quality)
            else:
                render = partial(catalog.transition_frame, *overlay, index, quality)
                frame = catalog.cached_transition_frame(*overlay, index, quality)
            if frame is None:
                if synchronous or not self._started:
                    # Only an explicit frame presentation reserves this timeline.
                    # Cold cleanup and gaze reads may be superseded by idle ticks.
                    outer_serial = self._preparing_pose_serial
                    self._preparing_pose_serial = self._timeline_serial
                    try:
                        frame = self._prepare_live_pose(render)
                    finally:
                        self._preparing_pose_serial = outer_serial
                else:
                    scale, dpr_key, cap, _ = self._target_surface_parameters()
                    dpr = dpr_key / 1000
                    ready = self._ready_surface(identity, scale, dpr, cap)
                    if ready is not None:
                        frame, scaled, mask = ready
                        if idle_clock is not None and mask is None:
                            self.window.prepare_idle_strip(
                                frame, frame.image, idle_clock, native=True, preloader=self._preloader,
                            )
                        self._show_frame(frame, prescaled=scaled, prescaled_mask=mask)
                        return True
                    self._preloader.request_frame(identity, render, scale, dpr, cap_to_native=cap, urgent=True)
                    self._watch_stream_frame(identity, scale, dpr, cap)
        if frame is None:
            return False
        if idle_clock is not None:
            self.window.prepare_idle_strip(frame, frame.image, idle_clock, native=True, preloader=self._preloader)
        self._show_frame(frame)
        return True

    def _request_composite_pose(
        self, action, index, key, scale, dpr, quality, *, overlay, resident, urgent,
    ) -> None:
        catalog = self.catalog
        cap = self._cap_to_native()
        self._preloader.request_frame(
            key, partial(catalog.preload_frame, action, index, quality, overlay=overlay,
                         scale_percent=scale, screen_dpr=dpr, cap_to_native=cap),
            scale, dpr, urgent=urgent, resident=resident, cap_to_native=cap,
            priority=catalog.resident_priority(action) if resident else 0,
            tag=(self._current_form(), quality, action),
        )

    def _queue_composite_horizon(
        self, action, index, scale, dpr, quality, *, overlay, loop, resident,
    ) -> None:
        catalog = self.catalog
        cap = self._cap_to_native()
        poses = (index, *catalog.upcoming_frame_indices(action, index, loop=loop, lookahead_frames=16))
        keys = [catalog.frame_request_key(action, pose, quality, overlay=overlay) for pose in poses]
        self._preloader.prune_frames(keys, scale, dpr, cap_to_native=cap)
        need_strips = False
        for offset, (pose, key) in enumerate(zip(poses, keys, strict=True)):
            if self._preloader.is_frame_cached(key, scale, dpr, cap_to_native=cap):
                continue
            need_strips = True
            self._request_composite_pose(action, pose, key, scale, dpr, quality, overlay=overlay, resident=resident,
                                         urgent=offset <= 1)
        if need_strips:
            self._queue_action_rows(action, index, quality, loop=loop)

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

    def _strip_row_request(
        self, action: ActionKey, atlas: str, row: int, col: int, scale: int, dpr: float, quality: str,
        *, resident: bool, overlay: tuple[str, str] | None = None, opening: bool = False,
        opening_cells: tuple[tuple[object, ...], ...] | None = None,
    ) -> tuple[object, Callable, dict[str, object]]:
        catalog = self.catalog
        cap = self._cap_to_native(action)
        wide = overlay is None and catalog.is_wide_action(action)
        token = self._playback_token
        key = self._strip_job_key(action, overlay, atlas, row, scale, dpr, quality, cap)
        if overlay is None:
            cache = self._preloader.surface_cache
            dpr_key = round(dpr * 1000)
            decoder = partial(
                catalog.decode_strip_batch, action, use_canonical_mirror=True,
                contains_ready_key=lambda identity: cache.contains_ready_key((identity, scale, dpr_key, cap)),
            )
            if wide and not opening and catalog.spec(action).loops == 1:
                def is_cell_useful(index, _identity):
                    playhead = self._strip_playhead
                    return playhead is None or playhead[:2] != (token, action) or index >= playhead[2] - 2

                decoder = partial(decoder, is_cell_useful=is_cell_useful)
        else:
            decoder = partial(catalog.decode_transition_strip_batch, *overlay)

        row_cells = catalog.row_frame_identities(action, atlas, row, quality, canonical=True, overlay=overlay)
        restricted = frozenset(opening_cells) if opening_cells is not None and opening_cells != row_cells else None

        def decode(is_current, on_frame, on_decoded):
            work = decoder
            if restricted is not None:
                remaining = set(restricted)

                def is_opening_cell(_index, identity):
                    if identity not in remaining:
                        return False
                    remaining.remove(identity)
                    return True

                work = partial(decoder, is_cell_useful=is_opening_cell)
            return work(atlas, row, scale, dpr, quality, start_col=col, cap_to_native=cap,
                           is_current=is_current, on_frame=on_frame, on_decoded=on_decoded)

        identities = opening_cells if opening_cells is not None else row_cells
        if wide or opening_cells is not None:
            row_bytes = self._wide_cell_bytes(action, atlas, scale, dpr, quality, cap) * len(set(identities))
        else:
            row_bytes = catalog.strip_surface_bytes(action, scale, dpr, quality, cap_to_native=cap)
        cell = catalog._atlas_definitions[atlas]
        native_size = cell.cell_width, cell.cell_height
        ratio = catalog.definition(action).pixel_ratio or catalog.pixel_ratio
        scaled = overlay is None and catalog._scaled_physical_size(
            *native_size, ratio, scale, dpr, cap_to_native=cap,
        ) != native_size
        options = dict(
            resident=resident, priority=catalog.resident_priority(action) if resident else 0,
            tag=(self._current_form(), quality, action), decode_bytes=catalog.strip_decode_bytes(atlas, row, scaled=scaled),
            surface_bytes=row_bytes, frame_identities=identities,
            cap_to_native=cap, stagger_decode=not catalog.parallel_strip_decode(action, atlas),
            latency_class=self._strip_latency_class(action, atlas, scale, dpr, cap), decoded_callback=True,
        )
        return key, decode, options

    def _strip_latency_class(self, action, atlas, scale, dpr, cap):
        cell = self.catalog._atlas_definitions[atlas]
        return (self.catalog.is_wide_action(action), cell.cell_width, cell.cell_height,
                self.catalog.definition(action).pixel_ratio, scale, round(dpr * 1000), cap)

    def _wide_cell_bytes(self, action, atlas, scale, dpr, quality, cap) -> int:
        catalog = self.catalog
        cols = catalog._atlas_dimensions[atlas][0] // catalog._atlas_definitions[atlas].cell_width
        result = catalog.strip_surface_bytes(action, scale, dpr, quality, cap_to_native=cap) // cols
        if self.window.uses_window_mask:
            # The 1-bit Qt mask has 32-bit row alignment at logical widget size.
            cell = catalog._atlas_definitions[atlas]
            definition = catalog.definition(action)
            ratio = max(1.0, float(definition.pixel_ratio or catalog.pixel_ratio))
            width = max(1, round(cell.cell_width * scale / (100 * ratio)))
            height = max(1, round(cell.cell_height * scale / (100 * ratio)))
            result += ((width + 31) // 32) * 4 * height
        return result

    def _request_strip_row(
        self, action: ActionKey, atlas: str, row: int, col: int, scale: int, dpr: float, quality: str,
        *, resident: bool, overlay: tuple[str, str] | None = None, opening: PlaybackTransaction | None = None,
        pinned: bool = False, urgent: bool = False,
    ) -> bool:
        key, decode, options = self._strip_row_request(
            action, atlas, row, col, scale, dpr, quality, resident=resident, overlay=overlay, opening=opening is not None,
        )
        if opening is None:
            idle_prefetch = (overlay is None and self.catalog.pack_tier == "uhd"
                             and self.catalog.definition(action).role is ActionRole.IDLE)
            return self._preloader.request_strip_batch(
                key, decode, scale, dpr, stream_publish=True, pinned=pinned, urgent=urgent,
                idle_prefetch=idle_prefetch, **options,
            )
        self._preloader.request_opening_strip_batch(
            key, decode, opening, scale, dpr, opening_identity=opening.opening_identity, **options,
        )
        return True

    def _queue_strip_batches(
        self, action: ActionKey, frame_index: int, scale: int, dpr: float, quality: str,
        *, loop: bool | None = None, resident: bool = False,
    ) -> bool:
        return self._queue_strip_horizon(action, frame_index, scale, dpr, quality, loop=loop, resident=resident)

    def _queue_transition_batches(
        self, from_form: str, to_form: str, frame_index: int, scale: int, dpr: float, quality: str,
    ) -> bool:
        effect = self.catalog.form_transition_effect
        if effect is not None:
            return self._queue_strip_horizon(effect.action, frame_index, scale, dpr, quality, overlay=(from_form, to_form))
        return False

    def _queue_strip_horizon(
        self, action: ActionKey, frame_index: int, scale: int, dpr: float, quality: str,
        *, overlay: tuple[str, str] | None = None, loop: bool | None = None, resident: bool = False,
        horizon_rows: int | None = None,
    ) -> bool:
        catalog = self.catalog
        cap = self._cap_to_native(action)
        if overlay is None and (
            catalog.is_wide_action(action) or (not resident and catalog.needs_strip_prefix(action, quality))
        ):
            return self._queue_wide_horizon(action, frame_index, scale, dpr, quality, cap, loop)
        horizon: list[tuple[str, int]] = []
        args = dict(
            is_cached=lambda identity: self._preloader.is_frame_cached(identity, scale, dpr, cap_to_native=cap),
            available_stream_bytes=self._preloader.surface_cache.available_stream_bytes(),
            cap_to_native=cap, horizon_out=horizon,
        )
        if overlay is None:
            if horizon_rows is not None:
                args["horizon_rows"] = horizon_rows
            # A loop already running in the compositor usually has every
            # upcoming cell. Avoid building an extra key list on cold starts.
            if resident and self.window.playing_cached_idle(action):
                args["are_cached"] = lambda keys: self._preloader.are_frames_cached(
                    keys, scale, dpr, cap_to_native=cap,
                )
            plans = catalog.upcoming_strip_batch_plans(
                action, frame_index, scale, dpr, quality, loop=loop, use_canonical_key=True, **args,
            )
            if horizon_rows is not None and not plans:
                return True
        else:
            plans = catalog.upcoming_transition_batch_plans(*overlay, frame_index, scale, dpr, quality, **args)
        if horizon:
            self._preloader.prune_strip_batches(
                self._strip_job_key(action, overlay, atlas, row, scale, dpr, quality, cap) for atlas, row in horizon
            )
        cell = catalog.strip_surface_key(action, frame_index, quality)
        accepted = True
        for atlas, row, col in plans:
            row_resident = resident or (
                overlay is None and self._is_resident_prefix(action, atlas, row, quality)
            )
            if self._request_strip_row(
                action, atlas, row, col, scale, dpr, quality, resident=row_resident, overlay=overlay,
                urgent=cell is not None and cell[2:5] == (atlas, row, col),
            ) is False:
                accepted = False
        return accepted

    def _queue_wide_horizon(
        self, action: ActionKey, index: int, scale: int, dpr: float, quality: str, cap: bool, loop: bool | None,
        *, preparing_rows: frozenset[tuple[str, int]] | None = None,
    ) -> bool:
        catalog = self.catalog
        cache = self._preloader.surface_cache
        spec = catalog.spec(action)
        cell = catalog.strip_surface_key(action, index, quality)
        rows = catalog._row_frame_map(action, quality)
        entries = rows[cell[2:4]] if cell is not None else ()
        row_duration = spec.frame_start_ms(entries[-1][0] + 1) - spec.frame_start_ms(entries[0][0]) if entries else spec.frame_ms
        opening = self._opening_runway
        opening_rows = preparing_rows if preparing_rows is not None else frozenset()
        row_count = 6
        speed = self._playback.speed_multiplier(self)
        if preparing_rows is None and opening is None and cell is not None:
            row_ms = row_duration * speed
            row_count = self._preloader.strip_horizon_rows(
                row_ms, latency_class=self._strip_latency_class(action, cell[2], scale, dpr, cap),
            )
            if row_ms > 0 and catalog.pack_tier == "uhd" and catalog.is_wide_action(action):
                # Keep room for a burst of delayed reads plus decoding before
                # p90 can react. The current row may be almost spent. The shared
                # ledger below can still shrink this plan to fit sibling pins.
                row_count = min(8, max(row_count, 1 + ceil(_UHD_WIDE_BUFFER_MS / row_ms)))
        current = self.window.current_frame
        displayed = None
        if (current is not None and len(current.identity) == 5 and current.identity[0] == catalog.pet_id
                and current.identity[2] == quality and current.identity[1] in catalog.action_ids
                and self._cap_to_native(current.identity[1]) == cap):
            displayed = catalog.strip_surface_key(current.identity[1], current.identity[3], quality)
        # Compute the natural horizon once, including the real clip end. Only
        # the atomic ledger can price overlap with opening or sibling pins.
        desired = catalog.upcoming_strip_batch_plans(
            action, index, scale, dpr, quality, loop=loop, available_stream_bytes=cache.max_bytes,
            cap_to_native=cap, use_canonical_key=True, horizon_rows=row_count,
        )
        # A simple strip layer has one atlas. Reuse the immutable row keys
        # while shrinking a plan and probing which cells still need decoding.
        row_keys = {
            (atlas, row): catalog.row_frame_identities(action, atlas, row, quality, canonical=True)
            for atlas, row, _ in desired if (atlas, row) not in opening_rows
        }
        size = self._wide_cell_bytes(action, desired[0][0], scale, dpr, quality, cap) if row_keys else 0
        for count in range(max(1, len(desired)), 0, -1):
            candidates = desired[:count]
            planned = {}
            if displayed is not None:
                planned[displayed] = self._wide_cell_bytes(current.identity[1], displayed[2], scale, dpr, quality, cap)
            for atlas, row, _ in candidates:
                for identity in row_keys.get((atlas, row), ()):
                    planned[identity] = size
            if cache.reserve_stream_plan(self._strip_plan, planned, scale, dpr, cap_to_native=cap):
                break
        else:
            return False
        if opening is not None:
            self._preloader.release_opening_reservation(opening)
            self._opening_runway = None
        # A cold WebP read can take several authored rows. On a real miss, a
        # FIFO of already impossible deadlines can otherwise starve the whole
        # clip. Keep the full reservation and let in-progress jobs publish any
        # fresh cells. Only discard queued work too late to aid this playhead.
        accepted = len(candidates) == len(desired)
        if (preparing_rows is None and opening is None and cell is not None
                and spec.loops == 1 and not loop and catalog.is_wide_action(action)
                and self._strip_playhead == (self._playback_token, action, index)
                and not cache.contains_ready_key((cell, scale, round(dpr * 1000), cap))):
            recovery_ms = self._preloader.strip_recovery_ms(
                self._strip_latency_class(action, cell[2], scale, dpr, cap),
            ) / speed
            if recovery_ms > row_duration:
                earliest = spec.frame_start_ms(index) + recovery_ms
                for offset, (atlas, row, _) in enumerate(candidates):
                    last = rows[atlas, row][-1][0]
                    if spec.frame_start_ms(last + 1) > earliest or offset == len(candidates) - 1:
                        candidates = candidates[offset:]
                        break
        self._preloader.prune_strip_batches(
            self._strip_job_key(action, None, atlas, row, scale, dpr, quality, cap)
            for atlas, row, _ in candidates
        )
        for atlas, row, col in candidates:
            if (atlas, row) in opening_rows:
                continue
            identities = row_keys[atlas, row]
            if not self._preloader.are_frames_cached(identities, scale, dpr, cap_to_native=cap):
                if self._request_strip_row(
                    action, atlas, row, col, scale, dpr, quality,
                    resident=self._is_resident_prefix(action, atlas, row, quality),
                    urgent=cell is not None and cell[2:4] == (atlas, row),
                ) is False:
                    accepted = False
        # Keep the two previous poses used by _present_stream_fallback.
        if (preparing_rows is None and opening is None and cell is not None
                and spec.loops == 1 and not loop and catalog.pack_tier == "uhd"
                and catalog.is_wide_action(action) and self._preview_scale_percent is None
                and not self._showcase_active and not self._playback._preview_clip
                and self._strip_playhead == (self._playback_token, action, index)
                and catalog.definition(action).layers[0].frame_map is None
                and (index - 2) * self._wide_cell_bytes(action, cell[2], scale, dpr, quality, cap)
                >= cache.max_bytes):
            self._render_session.surface_cache.trim_spent_streams(frozenset((action,)), before=index - 2)
        return accepted

    def _is_resident_prefix(self, action: ActionKey, atlas: str, row: int, quality: str) -> bool:
        if (action != self.catalog.idle_action_for(self._current_form())
                and self.catalog.definition(action).role is not ActionRole.MOVE):
            return False
        rows = self.catalog._row_frame_map(action, quality)
        return (atlas, row) in islice(rows.keys(), 2)

    def _warm_click_prefix(self, action: ActionKey) -> None:
        """Speculate on one candidate without changing the playback target or owner."""
        self._cancel_click_prefix()
        if (not self._started or self._shut_down or self._visual_suspended or self._pending_transaction is not None
                or self._paused_idle_frame is not None or self._preview_scale_percent is not None
                or self.host._pack_media_blocked(self.catalog.manifest_path)
                or action not in self.catalog.action_ids or not self.catalog.streams_action(action)):
            return
        if self.window.can_use_video_opening(action, 0):
            self.window.warm_click_video(action)
            return
        self._click_prefix = object()
        self._request_speculative_opening(action, self._click_prefix)

    def _request_speculative_opening(self, action: ActionKey, token: object) -> None:
        scale, dpr_key, cap, quality = self._target_surface_parameters(action)
        dpr = dpr_key / 1000
        for (atlas, row), keys in self.catalog.opening_strip_cells(action, quality, row_count=2).items():
            if self._preloader.are_frames_cached(keys, scale, dpr, cap_to_native=cap):
                continue
            key, decode, options = self._strip_row_request(
                action, atlas, row, keys[0][4], scale, dpr, quality, resident=False, opening=True, opening_cells=keys,
            )
            self._preloader.request_strip_batch(
                key, decode, scale, dpr, pinned=True, speculative=token, stream_publish=True, **options,
            )

    def _cancel_click_prefix(self) -> None:
        self.window.cancel_click_video()
        token, self._click_prefix = self._click_prefix, None
        if token is not None:
            self._preloader.cancel_speculative(token)

    def _warm_walk_row(self) -> None:
        """Prepare one row per idle tick, yielding to any real request."""
        self._walk_due = monotonic() + 0.07
        catalog = self.catalog
        if (self._shut_down or not self._started or self._pending_transaction is not None
                or self._visual_suspended or self._paused_idle_frame is not None
                or self._preview_scale_percent is not None or self._click_prefix is not None
                or self.window.body_click_pending or self._preloader.inflight_strip_bytes()):
            return
        form = self._current_form()
        scale, dpr_key, _, quality = self._target_surface_parameters()
        budget = self._resident_budget_bytes()
        signature = (catalog, form, scale, dpr_key, quality, budget, self._settings.wander_enabled)
        refresh = self._walk_form != signature or self._walk_recheck
        if not refresh and not self._walk_rows and not self._walk_clips:
            self._walk_due = monotonic() + 1.0
            return
        if self.host._pack_media_blocked(catalog.manifest_path):
            return
        dpr = dpr_key / 1000
        if refresh:
            if self._walk_form != signature:
                self.window.reset_walk_sheets()
            self._walk_recheck = False
            self._walk_clips = []
            self._walk_form = signature
            self._walk_rows = self._idle_spares(form, scale, dpr, quality, budget)
        if self._walk_clips and self.window.prepare_walk_sheet(self._walk_clips[0], quality):
            self._walk_clips.pop(0)
        while self._walk_rows:
            action, atlas, row, cells, resident = self._walk_rows.pop(0)
            if self._preloader.are_frames_cached(cells, scale, dpr, cap_to_native=self._cap_to_native(action)):
                continue
            key, decode, options = self._strip_row_request(
                action, atlas, row, cells[0][4], scale, dpr, quality, resident=resident,
                opening=True, opening_cells=cells,
            )
            self._preloader.request_strip_batch(
                key, decode, scale, dpr, pinned=True, speculative=object(), idle_prefetch=True,
                stream_publish=True, **options,
            )
            break
        if not self._walk_rows and not self._walk_clips:
            self._walk_due = monotonic() + 1.0

    def _idle_spares(self, form, scale, dpr, quality, budget):
        catalog = self.catalog
        walk = []
        peers = []

        def rows(action, limit, space, resident):
            if (not catalog.streams_action(action) or catalog.is_wide_action(action)
                    or catalog.video_cell(action, 0) is None):
                return [], 0
            cost = catalog.strip_surface_bytes(action, scale, dpr, quality, cap_to_native=self._cap_to_native(action))
            count = min(limit, space // cost) if cost > 0 else 0
            if count <= 0:
                return [], 0
            cells = catalog.opening_strip_cells(action, quality, row_count=count)
            batch = [(action, a, r, k, resident) for (a, r), k in islice(cells.items(), count)]
            return batch, len(batch) * cost

        if self._settings.wander_enabled and catalog.allows_wander_for(form):
            moves = catalog.movement_actions_for(form, 1, include_burst=False)
            action = max(moves, key=lambda option: option.autoplay_weight, default=None)
            if action is not None and action.role is ActionRole.MOVE:
                self._walk_clips = [key for key in (
                    action.action_id, catalog.bound_burst_for(form, 1), action.takeoff_action, action.land_action,
                ) if key is not None]
                walk, _ = rows(action.action_id, 26, min(490 * 1024**2, budget * 3 // 5), True)
        remaining = min(144 * 1024**2, budget // 5)
        for other in catalog.form_keys:
            if other == form:
                continue
            opening, used = rows(catalog.idle_action_for(other), 2, remaining, False)
            peers.extend(opening)
            remaining -= used
        return walk[:2] + peers + walk[2:]

    def _prime_idle_gap(self, action: ActionKey, index: int, quality: str) -> None:
        """Use the existing strip workers to cover one late read, within the resident budget."""
        catalog = self.catalog
        scale = self._effective_scale_percent()
        dpr = max(1.0, self.window.devicePixelRatioF())
        cap = self._cap_to_native(action)
        if not catalog.prefers_resident_surfaces(
            action, scale, dpr, budget_bytes=self._resident_budget_bytes(), cap_to_native=cap,
        ):
            return
        # The second row can fall outside an older prefetch horizon.
        # Refresh both the row plan and the worker's valid-key set.
        self._queue_strip_horizon(
            action, index, scale, dpr, quality, loop=True, resident=True, horizon_rows=2,
        )

    def _prepare_idle_standby(self, action: ActionKey, quality: str) -> None:
        """Cover a late hardware seek with one exact idle row, once per wide action."""
        catalog = self.catalog
        spec = catalog.spec(action)
        if spec.loops != 1 or spec.hold_ms or catalog.definition(action).layers[0].frame_map is not None:
            return
        idle = catalog.idle_action_for(self._current_form())
        cell = catalog.strip_surface_key(idle, 0, quality)
        if cell is None or not self.window.can_use_video_opening(idle):
            return
        atlas, row, col = cell[2:5]
        scale, dpr = self._effective_scale_percent(), max(1.0, self.window.devicePixelRatioF())
        keys = catalog.row_frame_identities(idle, atlas, row, quality, canonical=True)
        if keys and not self._preloader.are_frames_cached(keys, scale, dpr, cap_to_native=self._cap_to_native(idle)):
            self._request_strip_row(idle, atlas, row, col, scale, dpr, quality, resident=True)

    def _prefetch_action_opening(
        self, action: ActionKey | None, *, row_count: int = 2, pin_resident: bool = False
    ) -> None:
        """Protect opening physical rows across takeoff and action-end -> idle handoffs."""
        catalog = self.catalog
        if (action is None or not self._started or self._shut_down or self._visual_suspended
                or self._paused_idle_frame is not None
                or self._preview_scale_percent is not None or self.host._pack_media_blocked(catalog.manifest_path)
                or action not in catalog.action_ids
                or self.window.can_use_video_opening(action, 0)):
            return
        quality = self._effects_quality()
        if not catalog.streams_action(action) or catalog._simple_strip_layer(action, quality) is None:
            self._queue_action_rows(action, 0, quality)
            return
        scale = self.scale_percent
        dpr = max(1.0, float(self.window.devicePixelRatioF()))
        cap = self._cap_to_native(action)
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
                resident=(resident or self._is_resident_prefix(action, atlas, row, quality))
                if idx < 2 else (resident and not pin_resident),
                pinned=True,
            )

    def _queue_action_rows(
        self, action: ActionKey, frame_index: int, quality: str, *, loop: bool | None = None
    ) -> None:
        if self._visual_suspended:
            return
        catalog = self.catalog
        rows = (
            catalog.upcoming_rows_for_action(action, frame_index, quality)
            if loop is None
            else catalog.upcoming_rows_for_action(action, frame_index, quality, loop=loop)
        )
        for aid, row in rows:
            self._preloader.request_lookahead(
                (id(catalog), aid, row), partial(catalog.preload_row, aid, row),
                decode_bytes=catalog.strip_decode_bytes(aid, row),
            )

    def _nearest_look_pose(self, degrees: float) -> tuple[ActionKey, int]:
        form = self._current_form()
        nearest = self._presentation.nearest_look_degrees(
            self.catalog.look_degrees_for(form), degrees,
        )
        return self.catalog.look_pose_for(form, nearest)

    def _nearest_rendered_look_frame(self, degrees: float) -> RenderedFrame | None:
        action, index = self._nearest_look_pose(degrees)
        catalog, quality = self.catalog, self._effects_quality()
        frame = catalog.cached_rendered_frame(action, index, quality)
        return frame if frame is not None else self._prepare_live_pose(partial(catalog.rendered_frame, action, index, quality))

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
        if self._visual_suspended:
            self._hidden_deadlines.add("autonomous")
            return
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
        self._drag_timer.stop()
        self._drag_target = None
        press = self.window.active_drag_press
        if self._shut_down:
            return
        self.behavior.begin_drag()
        self.host._publish_input_snapshot()
        self.ui.close_popover(instance_id=self.instance_id)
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
        if self.is_closing or self.window.active_drag_press is not press:
            return
        self._sync_animation_timer_pacing()

    def _display_interval_ms(self) -> int:
        screen = self.window.screen()
        hz = screen.refreshRate() if screen is not None else 0
        return max(1, round(1000 / hz)) if hz > 0 else 16

    def _drag_to(self, target: QPoint) -> None:
        if self._shut_down:
            return
        if self._drag_timer.isActive():
            self._drag_target = QPoint(target)
            return
        self._drag_timer.start(self._display_interval_ms())
        self.window.move_pet(QPointF(target))
        self._refresh_hover_snapshot()

    def _flush_drag_target(self) -> None:
        target, self._drag_target = self._drag_target, None
        if target is not None and self.behavior.mode is BehaviorMode.DRAGGING:
            self._drag_to(target)

    def _place_drag_target(self, target: QPoint) -> None:
        size = self._pet_size()
        center = QPoint(round(target.x() + size.width / 2), round(target.y() + size.height / 2))
        area = self.host._screens.area_at(center)
        clamped = clamp_position(Point(target.x(), target.y()), size, area)
        if self._pet_position() != clamped:
            self._move_window(clamped)

    def _finish_drag(self, target: QPoint) -> None:
        self._drag_target = target
        self._end_drag()

    def _end_drag(self) -> None:
        self._drag_timer.stop()
        target, self._drag_target = self._drag_target, None
        if not self._shut_down and self.behavior.mode is BehaviorMode.DRAGGING:
            self._place_drag_target(target if target is not None else self.window.pet_position().toPoint())
            self.window.snap_motion_origin()
            self._save_window_position()
        self.behavior.end_drag()
        self.host._publish_input_snapshot()
        self._schedule_wander()
        self._defer_autonomous()
        self._schedule_autonomous()
        self._sync_animation_timer_pacing()

    def _restore_position(self) -> None:
        screens, primary_name = self._screen_rectangles()
        _, position = restore_window_position(
            self.settings, screens, primary_name, self._pet_size()
        )
        self._move_window(position)

    def _save_window_position(self) -> None:
        body = (self._preview_body_rect if self.is_closing and self._preview_scale_percent is not None
                and self._preview_body_rect is not None else self.window.body_global_rect())
        placement = self.host._screens.save_position(body, self.settings)
        self.screen_name, self.relative_x, self.relative_y = (
            placement.screen_name, placement.relative_x, placement.relative_y
        )
        if self.instance_id in self._settings.instances:
            # Closing captures the final geometry after the host has stopped accepting edits.
            save = self.host._merge_instance_settings if self.is_closing else self.host.update_instance_settings
            save(self.instance_id, screen_name=self.screen_name, relative_x=self.relative_x, relative_y=self.relative_y)

    def _screen_rectangles(self) -> tuple[dict[str, Rect], str]:
        return self.host._screens.rectangles()

    def _name_for_screen(self, target: object) -> str:
        return self.host._screens.name_for_screen(target)

    _rect_from_qrect = staticmethod(rect_from_qrect)

    def _current_screen_area(self) -> Rect:
        return self.host._screens.area_at(self.window.body_global_rect().center().toPoint())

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
        self.ui.reanchor_popover(self.instance_id)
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

    @staticmethod
    def _catalog_audio_paths(catalog: AnimationCatalog) -> Iterator[Path]:
        for action_id in catalog.action_ids:
            definition = catalog.definition(action_id)
            if definition.audio_path is not None:
                yield definition.audio_path

    def _on_timeline_action_started(self, action: ActionKey) -> None:
        self._timeline_serial += 1
        self._music_replaced_action = None
        if hasattr(self, "ui"):
            self.ui.runtime_changed(self.instance_id)
        if (not self._started or self._shut_down or self._restoring_form or self._visual_suspended
                or self._paused_idle_frame is not None
                or self.host._pack_media_blocked(self.catalog.manifest_path)):
            return
        if self._pending_playback is None and action in self.catalog.action_ids:
            self._set_strip_context(action, self.multiform.transition_overlay)
        if self._playback.action_visual_only:
            return
        self._reconcile_action_audio(action, retiring_previous=True)

    def _reconcile_action_audio(self, action: ActionKey, *, retiring_previous: bool = False) -> None:
        if (not self._started or self._shut_down or self._restoring_form or self._visual_suspended
                or self._paused_idle_frame is not None or self._playback.action_visual_only
                or self.host._pack_media_blocked(self.catalog.manifest_path)):
            return
        if not retiring_previous:
            if self.timeline.action != action or self._music_replaced_action != action:
                self._music_replaced_action = None
                return
            if self.voice.busy:
                # Never talk over an active voice line when background music pauses or switches.
                self._music_replaced_action = None
                return
        self._music_replaced_action = None
        try:
            if self._action_has_dedicated_audio(action):
                if retiring_previous and self._sfx_handle is not None and self._sounding_action != action:
                    self._stop_action_audio()
                definition = self.catalog.definition(action)
                handle = self.host.sfx_arbitrator.play_sfx(
                    self.instance_id, self.generation, self._audio_player, definition.audio_path,
                    volume=definition.audio_volume, loop=definition.audio_loop,
                    on_finished=self._on_action_audio_finished,
                    manual=self._playback.action_audio_manual,
                )
                if handle is not None:
                    self._sfx_handle = handle
                    self._sounding_action = action
                    if self.voice.busy:
                        self._interrupt_voice()
                self._sync_music_ducking()
            else:
                self._stop_action_audio()
                if (action in self.catalog.action_ids and self.catalog.definition(action).audio_path is not None
                        and self.music.replaces_action_audio(
                            action, instance_id=self.instance_id, generation=self.generation,
                        )):
                    self._music_replaced_action = action
        except Exception:
            self._on_action_audio_finished()
            self.host.logger.exception("Could not update audio for action %s", action)

    def _effective_action_weight(self, action: ActionKey, default_weight: int) -> int:
        return self._settings.overrides_for(self.catalog.pet_id).action_weights.get(
            action, default_weight
        )


_DEFAULT_PET_NOW_MS = PetInstance._now_ms


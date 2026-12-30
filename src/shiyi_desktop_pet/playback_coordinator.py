"""Coordinate access to the shared animation timeline and action completion."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QPoint, Qt, Signal, Slot

from .animation_player import AnimationTimeline, PlaybackStep
from .behavior import BehaviorEngine, BehaviorMode
from .gaze import GazeSmoother
from .geometry import Point, clamp_position
from .models import (
    ActionId, ActionKey, ActionRole, AnimationSpec, PetActionDefinition, is_manual_only_action,
)
from .multiform import MultiformController, RuntimeCommand, RuntimeCommandKind
from .wander_motion import mirrored_sequence_actions, motion_delay_ms, movement_speed, transition_action

if TYPE_CHECKING:
    from ._dcomp_idle import IdleClock
    from .animation_catalog import AnimationCatalog
    from .app import DesktopPetApplication
    from .pet_instance import PetInstance
    from .models import PetTransformationDefinition

    PetRuntime = DesktopPetApplication | PetInstance


_ANIMATION_SPEED = {"slow": 1.25, "normal": 1.0, "fast": 0.75}
_CURSOR_STILL_MS = 8_000
_AUTONOMOUS_MIN_DELAY_MS = 15_000
_AUTONOMOUS_MAX_DELAY_MS = 35_000
_VOICE_RETRY_MS = 1_000
_WANDER_PROFILES: dict[str, tuple[int, int, float | None]] = {
    "quiet": (8_000, 18_000, 0.25),
    "standard": (2_000, 6_000, None),
    "active": (1_000, 3_000, None),
}


def _configured_action_duration_ms(spec: AnimationSpec) -> int:
    """Return the configured duration of one finite action playback."""

    if spec.loops is None:
        raise ValueError("finite action duration requires a repeat count")
    return spec.cycle_ms * spec.loops + spec.hold_ms


def _scripted_spec(spec: AnimationSpec, controller: MultiformController) -> AnimationSpec:
    if controller.transition_overlay is not None or (
        spec.loops is None and (controller.playing_form_switch or controller.complete_loop_once)
    ):
        return replace(spec, loops=1)
    return spec


class PlaybackOwner(StrEnum):
    SUSPENDED = "suspended"
    SCRIPTED = "scripted"
    FIXED_LOOK = "fixed look"
    MANUAL = "manual"
    WANDER = "wander"
    BASE = "base"


class _ShowcaseMotion(StrEnum):
    FLIGHT = "flight"
    BURST = "burst"


@dataclass(frozen=True, slots=True)
class _SpeakingLoop:
    action: ActionKey
    token: int
    started_ms: int


class PlaybackCoordinator(QObject):
    """Advance playback and arbitrate actions that share the same clock."""

    _speaking_loaded = Signal(object, object, object, object)

    def __init__(self, behavior: BehaviorEngine, timeline: AnimationTimeline) -> None:
        super().__init__()
        self.behavior = behavior
        self.timeline = timeline
        self._clock_start = timeline.started_ms
        self._clock_wall = timeline.started_ms
        self._clock_source = 0.0
        self._clock_speed: float | None = None
        self._idle_clock: IdleClock | None = None
        self._move_end_ms: float | None = None
        self._weights_cache: dict[bool, tuple[tuple, tuple[tuple[ActionKey, int], ...]]] = {}
        self.gaze_smoother = GazeSmoother()
        self.last_tick_ms = 0.0
        self.fixed_look_degrees: float | None = None
        self.last_cursor_position = QPoint()
        self.last_cursor_move_ms = 0
        self.last_random_group: str | None = None
        self.last_action_played_ms: dict[ActionKey, int] = {}
        self.action_audio_manual = False
        self.action_visual_only = False
        self.autonomous_not_before_ms = 0
        self._showcase: deque[tuple[str, deque[ActionKey | _ShowcaseMotion]]] = deque()
        self.last_random_action: ActionKey | None = None
        self.live_gaze_active = False
        self._gaze_settled = False
        self._prefetched_wander_phase_action: ActionKey | None = None
        self._prefetched_return_idle_token: tuple[ActionKey, int] | None = None
        self._runtime_sequence_actions: deque[ActionKey] = deque()
        self._move_start_fraction_ms = 0.0
        self._move_elapsed_ms = 0.0
        self._move_remainder_x = 0.0
        self._preview_clip = False
        self._speaking: _SpeakingLoop | None = None
        self._voice_ready = False
        self._hidden_frame: tuple[ActionKey, int, str] | None = None
        self.click_transition: tuple[PetTransformationDefinition, int | None] | None = None
        self._speaking_loaded.connect(self._speaking_preloaded, Qt.ConnectionType.QueuedConnection)

    @property
    def showcase_active(self) -> bool:
        return bool(self._showcase)

    @property
    def speaking_action(self) -> ActionKey | None:
        return self._speaking.action if self._speaking is not None else None

    @property
    def _visible_speech(self) -> _SpeakingLoop | None:
        return self._speaking if self._voice_ready else None

    def is_idle_for_speaking(self, app: PetRuntime) -> bool:
        """Dedicated speaking actions only take visual ownership while standing idle."""
        return (
            app._pending_playback is None
            and self._timeline_owner(app) in {PlaybackOwner.BASE, PlaybackOwner.FIXED_LOOK}
        )

    def start_speaking(self, app: PetRuntime, action: ActionKey, token: int) -> bool:
        catalog = app.catalog
        if (action not in catalog.action_ids or app._visual_playback_suspended()
                or not self.is_idle_for_speaking(app)):
            return False
        quality = app._effects_quality()
        loop = _SpeakingLoop(action, token, app._now_ms())
        self._speaking = loop
        self._hidden_frame = None
        self._voice_ready = catalog.streams_action(action) or not catalog.needs_async_preload(action, quality)
        if self._voice_ready:
            self._render_speaking(app, loop, loop.started_ms)
        else:
            def preload() -> None:
                error = None
                try:
                    catalog.preload_action_atlases(action, quality)
                except Exception as exc:
                    error = exc.with_traceback(None)
                self._speaking_loaded.emit(app, catalog, loop, error)

            app._preloader.request_lookahead(("speaking", id(catalog), token), preload, pinned=True)
        app._sync_animation_timer_pacing()
        return True

    @Slot(object, object, object, object)
    def _speaking_preloaded(
        self, app: PetRuntime, catalog: AnimationCatalog, loop: _SpeakingLoop,
        error: Exception | None,
    ) -> None:
        if app._shut_down or self._speaking is not loop or app.catalog is not catalog:
            return
        if error is None and self.is_idle_for_speaking(app):
            self._voice_ready = True
            with app._recover_atlas_errors(), app.window.presentation_tick():
                self._render_speaking(app, loop, app._now_ms())
            app._sync_animation_timer_pacing()
        else:
            self._speaking = None
            self._voice_ready = False

    def stop_speaking(self, app: PetRuntime, token: int) -> None:
        if self._speaking is None or self._speaking.token != token:
            return
        self._speaking = None
        self._hidden_frame = None
        self._voice_ready = False
        # Let the original timeline render again, including after a staged window swap.
        if app.animation_timer.isActive() and not app._shut_down:
            app._sync_animation_timer_pacing()
            app._render_current_frame()

    @staticmethod
    def _render_speaking(app: PetRuntime, loop: _SpeakingLoop, now_ms: int) -> None:
        mouth_active, active_speech_ms = app.voice.speech_visual_state(loop.token, now_ms)
        if mouth_active:
            index = app.catalog.spec(loop.action).frame_index_at(active_speech_ms)
        else:
            index = 0
        app._show_action_frame(loop.action, index)

    def _preload_hidden_frame(self, app: PetRuntime, action: ActionKey, index: int) -> None:
        # The underlying timeline keeps advancing while speech owns the window.
        quality = app._effects_quality()
        key = (action, index, quality)
        if key != self._hidden_frame:
            self._hidden_frame = key
            app._queue_action_rows(action, index - 1, quality)

    def start(
        self, action: ActionKey, now_ms: int, *, manual: bool = False,
        performed_action: ActionKey | None = None, visual_only: bool = False,
    ) -> None:
        self.action_audio_manual = manual
        self.action_visual_only = visual_only
        self._reset_clock(now_ms)
        self.timeline.start(action, now_ms, performed_action=performed_action)

    @staticmethod
    def frame_owner(
        mode: BehaviorMode, *, fixed_look: bool, wander_target: bool
    ) -> PlaybackOwner:
        if mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}:
            return PlaybackOwner.SUSPENDED
        if mode is BehaviorMode.SCRIPTED_SEQUENCE:
            return PlaybackOwner.SCRIPTED
        if fixed_look:
            return PlaybackOwner.FIXED_LOOK
        if mode is BehaviorMode.MANUAL_ACTION:
            return PlaybackOwner.MANUAL
        if mode is BehaviorMode.WANDER and wander_target:
            return PlaybackOwner.WANDER
        return PlaybackOwner.BASE

    def execute_runtime_command(
        self, app: PetRuntime, command: RuntimeCommand, *, finished_action: ActionKey | None = None,
        manual: bool | None = None,
    ) -> None:
        self._preview_clip = False
        transition, voice_token = self.click_transition or (None, None)
        self.click_transition = None
        self._reset_runtime_movement(app)
        if command.kind in {RuntimeCommandKind.CLEANUP, RuntimeCommandKind.FINISH} or command.action is None:
            if transition and finished_action == transition.enter_action and app._current_form() == transition.to_form:
                app._sync_voice_form(click_voice_token=voice_token)
            else:
                app._sync_voice_form(autoplay=not self.showcase_active)
            if app._pending_playback is not None:
                app._cancel_playback_preload(resume_pacing=False, superseded=True)
            app._record_runtime_started(command)
            app._finish_scripted_playback()
            if self.showcase_active:
                self._advance_showcase(app)
            elif command.kind is RuntimeCommandKind.CLEANUP:
                self.start(app.catalog.idle_action_for(app._current_form()), app._now_ms())
                app._schedule_wander()
                self.schedule_autonomous(app)
                app._show_cleanup_frame()
                app._sync_animation_timer_pacing()
            elif (command.kind is RuntimeCommandKind.SET_FORM and self._needs_form_opening(app)):
                # Keep the outgoing pixels moving until the new form has its
                # exact first pose. The base clock starts inside the callback.
                idle = app.catalog.idle_action_for(app._current_form())
                app._start_when_ready(
                    idle, PlaybackOwner.BASE, lambda: self.resume_base(app),
                    allow_video_opening=app.window.can_resume_idle(idle, app._effects_quality()),
                )
            else:
                self.resume_base(app)
            return

        action = command.action
        if action not in app.catalog.action_ids:
            raise ValueError(f"unsupported action: {action}")
        if command.started_kind is not None or not app.multiform.playing_sequence:
            self._runtime_sequence_actions.clear()
            if command.started_kind == "sequence":
                sequence = app.multiform.sequence(command.started_key)
                self._runtime_sequence_actions.extend(
                    mirrored_sequence_actions(app, sequence, self.speed_multiplier(app))
                )
        performed = (
            self._runtime_sequence_actions.popleft() if self._runtime_sequence_actions else action
        )
        overlay = app.multiform.transition_overlay
        performed_def = app.catalog.definition(performed)
        if overlay is None and performed_def.role is ActionRole.BURST_MOVE:
            performed = app._motion.resolve_manual_burst_action(app, performed_def)
        if transition and finished_action == transition.enter_action and app._current_form() == transition.to_form:
            app._sync_voice_form(click_voice_token=voice_token)
        else:
            app._sync_voice_form(
                autoplay=not self.showcase_active and not app._action_has_dedicated_audio(performed),
            )
        app.autonomous_timer.stop()
        self.fixed_look_degrees = None
        app._interrupt_wander(reschedule=False)
        app._runtime_repeat_remaining = command.repeat_count
        app._runtime_step_hold_ms = command.hold_ms
        app._runtime_hold_until_ms = None
        if command.started_manual is not None:
            manual = command.started_manual
        elif manual is None:
            manual = finished_action is not None and self.action_audio_manual
        self._start_runtime_action(app, action, performed, command=command, manual=manual)

    def _start_runtime_action(
        self, app: PetRuntime, authored: ActionKey, action: ActionKey,
        *, command: RuntimeCommand | None = None, manual: bool,
    ) -> None:
        definition = app.catalog.definition(action)
        overlay = app.multiform.transition_overlay
        if overlay is None and definition.role is ActionRole.BURST_MOVE:
            action = app._motion.resolve_manual_burst_action(app, definition)
            definition = app.catalog.definition(action)
        self._move_elapsed_ms = 0.0
        app.voice.retire_visual()
        self.behavior.begin_scripted(action)
        explicit = manual and not self.showcase_active

        def start() -> None:
            if overlay is not None and self._visible_speech is None:
                app._show_action_frame(action, 0, overlay=overlay, loop=False, synchronous=True)
            elif definition.role is ActionRole.BURST_MOVE:
                self._prepare_burst_frame(app, definition)
            elif self._visible_speech is None:
                app._show_action_frame(action, 0, synchronous=True)
            app.window.flush_opening_pose()
            if app._shut_down or app._paused_idle_frame is not None:
                return
            now_ms = self._start_move_clock(app) if definition.role is ActionRole.MOVE else app._now_ms()
            if command is not None:
                app._record_runtime_started(command)
            if app._started:
                app.music.ensure_playing_for_action(
                    action, instance_id=app.instance_id, generation=app.generation,
                    explicit=explicit,
                    music_resume_token=(
                        command.music_resume_token if command is not None and not self.showcase_active else None
                    ),
                )
            self.start(authored, now_ms, manual=explicit, performed_action=action)
            self.last_action_played_ms[action] = now_ms

        app._start_when_ready(action, PlaybackOwner.SCRIPTED, start, overlay=overlay)

    def _prepare_burst_frame(self, app: PetRuntime, definition: PetActionDefinition) -> None:
        if self._visible_speech is None:
            app._show_action_frame(definition.action_id, 0, synchronous=True)
        app._motion.prepare_manual_burst(app, definition)

    def _reset_runtime_movement(self, app: PetRuntime, *, snap: bool = False) -> None:
        self._move_start_fraction_ms = 0.0
        self._move_elapsed_ms = 0.0
        self._move_remainder_x = 0.0
        app._motion.finish_manual_burst(app, snap=snap)
        app.window.snap_motion_origin()

    def clear_runtime_motion(self, app: PetRuntime) -> None:
        self.click_transition = None
        self._runtime_sequence_actions.clear()
        self._reset_runtime_movement(app)
        self.behavior.scripted_finished()
        if app._pending_playback is PlaybackOwner.SCRIPTED:
            app._cancel_playback_preload(superseded=True)

    def abort_pending_playback(
        self, app: PetRuntime, owner: PlaybackOwner, *, settle: bool = True,
    ) -> None:
        """Release a reservation whose opening pose will never be presented."""
        self._showcase.clear()
        if owner is PlaybackOwner.MANUAL:
            self._preview_clip = False
            self._reset_runtime_movement(app, snap=False)
            self.behavior.manual_finished()
        elif owner is PlaybackOwner.SCRIPTED:
            app.multiform.cancel_preserving_form(app._now_ms())
            app._finish_scripted_playback()
        elif owner is PlaybackOwner.WANDER:
            app._motion.reset()
            self._prefetched_wander_phase_action = None
        if self.behavior.mode in {BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN}:
            return
        now_ms = app._now_ms()
        if not settle:
            self.start(app.catalog.idle_action_for(app._current_form()), now_ms)
            return
        app._stop_action_audio()
        self._show_wander_idle(app, now_ms)
        self.schedule_wander(app)
        self.schedule_autonomous(app)
        app._retry_form_track_restore()

    def play_action(
        self, app: PetRuntime, action: ActionKey, *, defer_autonomous: bool, manual: bool = False,
        preview: bool = False, interaction_voice: bool = True, visual_only: bool = False,
        music_resume_token: int | None = None,
    ) -> None:
        if action not in app.catalog.action_ids:
            raise ValueError(f"unsupported action: {action}")
        app.autonomous_timer.stop()
        if defer_autonomous:
            self.defer_autonomous(app)
        self.fixed_look_degrees = None
        app._interrupt_wander(reschedule=False)
        definition = app.catalog.definition(action)
        if definition.role is ActionRole.BURST_MOVE:
            action = app._motion.resolve_manual_burst_action(app, definition)
            definition = app.catalog.definition(action)
        # IDLE from the manual command menu resumes normal behavior. Preview plays the clip itself.
        self._preview_clip = preview
        if preview or (
            definition.role is not ActionRole.IDLE
            and action != app.catalog.idle_action_for(app._current_form())
        ):
            app.voice.retire_visual()
        self.behavior.trigger_manual(action, play_idle_clip=preview)
        self._move_elapsed_ms = 0.0
        self._move_remainder_x = 0.0
        app._motion.finish_manual_burst(app, snap=False)
        effect = app.catalog.form_transition_effect
        overlay = None
        if preview and effect is not None and action == effect.action:
            form = app._current_form()
            overlay = (form, form)
        explicit = manual and not preview and not self.showcase_active

        def start() -> None:
            if definition.role is ActionRole.BURST_MOVE:
                self._prepare_burst_frame(app, definition)
            elif self._visible_speech is None:
                if overlay is not None:
                    app._show_action_frame(action, 0, overlay=overlay, loop=False, synchronous=True)
                else:
                    app._show_action_frame(action, 0, synchronous=True)
            app.window.flush_opening_pose()
            if app._shut_down or app._paused_idle_frame is not None:
                return
            now_ms = self._start_move_clock(app) if definition.role is ActionRole.MOVE else app._now_ms()
            if (explicit and definition.role is ActionRole.INTERACTION
                    and getattr(app.window, "dispatching_single_click", False) is True):
                now_ms += app.window.confirmed_click_delay_ms(action)
            if app._started and not visual_only:
                app.music.ensure_playing_for_action(
                    action, instance_id=app.instance_id, generation=app.generation,
                    explicit=explicit,
                    music_resume_token=music_resume_token if explicit else None,
                )
            self.start(action, now_ms, manual=explicit, visual_only=visual_only)
            self.last_action_played_ms[action] = now_ms
            if (
                not visual_only and interaction_voice and app._started and app.catalog.has_voice
                and not preview and not self.showcase_active
                and definition.role is ActionRole.INTERACTION
                and not app.catalog.is_speaking_action(action)
            ):
                app._speak(
                    trigger="interaction", action=action, autoplay=True,
                    allow_speaking_action=False,
                )
            if not preview and (
                definition.role is ActionRole.IDLE
                or action == app.catalog.idle_action_for(app._current_form())
            ):
                self.behavior.manual_finished()
                self.resume_base(app)

        if overlay is not None:
            app._start_when_ready(action, PlaybackOwner.MANUAL, start, overlay=overlay)
        else:
            app._start_when_ready(action, PlaybackOwner.MANUAL, start)

    def start_showcase(self, app: PetRuntime) -> None:
        self.cancel_showcase(app)
        self._preview_clip = False
        app.window.cancel_pending_click()
        app.voice.release_media()
        app._interrupt_wander(reschedule=False)
        app.autonomous_timer.stop()
        app._motion.finish_manual_burst(app, snap=False)
        app.multiform.cancel_preserving_form(app._now_ms())
        app._finish_scripted_playback()
        self.fixed_look_degrees = None
        self.live_gaze_active = False
        self.gaze_smoother.reset()
        app.behavior.request_gaze(None)

        catalog = app.catalog
        default = catalog.default_form
        forms = sorted(catalog.forms, key=lambda form: form.key != default)
        for form in forms:
            steps: deque[ActionKey | _ShowcaseMotion] = deque(catalog.showcase_actions(form.key))
            if catalog.allows_wander_for(form.key):
                if form.move_right_action is not None and form.move_left_action is not None:
                    steps.append(_ShowcaseMotion.FLIGHT)
                steps.append(_ShowcaseMotion.BURST)
            self._showcase.append((form.key, steps))
        if len(forms) > 1:
            self._showcase.append((default, deque()))
        self.defer_autonomous(app)
        self.behavior.manual_finished()
        self._advance_showcase(app)

    def _advance_showcase(self, app: PetRuntime) -> None:
        while self._showcase:
            form, steps = self._showcase[0]
            if form != app._current_form():
                command = app.multiform.showcase_transition(form, app._now_ms())
                self.execute_runtime_command(app, command)
                return
            if not steps:
                self._showcase.popleft()
                continue
            step = steps.popleft()
            if isinstance(step, _ShowcaseMotion):
                motion = app._motion
                if not motion.plan_showcase(app, burst=step is _ShowcaseMotion.BURST):
                    continue
                action = motion.action
                assert action is not None
                takeoff = transition_action(app.catalog, action, "takeoff")
                self._start_wander_clip(app, takeoff or action, "takeoff" if takeoff else "travel")
            else:
                self.play_action(app, step, defer_autonomous=False)
            return
        self.resume_base(app)

    def cancel_showcase(self, app: PetRuntime) -> bool:
        if not self.showcase_active:
            return False
        self._showcase.clear()
        self._prefetched_wander_phase_action = None
        app._cancel_playback_preload(resume_pacing=False)
        app.wander_timer.stop()
        app.autonomous_timer.stop()
        app._motion.reset()
        app._motion.finish_manual_burst(app, snap=False)
        app.multiform.cancel_preserving_form(app._now_ms())
        app._finish_scripted_playback()
        self.behavior.manual_finished()
        self.start(app.catalog.idle_action_for(app._current_form()), app._now_ms())
        app._stop_action_audio()
        app._sync_animation_timer_pacing()
        return True

    def tick(self, app: PetRuntime, now_ms: int | None = None, *, motion_ms: float | None = None) -> None:
        now_ms = app._now_ms() if now_ms is None else now_ms
        motion_ms = now_ms if motion_ms is None else motion_ms
        delta_seconds = min(0.1, max(0.0, (motion_ms - self.last_tick_ms) / 1000.0))
        self.last_tick_ms = max(self.last_tick_ms, motion_ms)
        if app._pending_playback is not None:
            if app._pending_idle_active():
                app._render_pending_idle(now_ms)
            elif loop := self._visible_speech:
                self._render_speaking(app, loop, now_ms)
            return
        owner = self._timeline_owner(app)
        if owner is PlaybackOwner.SUSPENDED:
            app._refresh_hover_snapshot()
            return
        # Keep movement, scripted boundaries and action SFX on their original clock.
        # Only the visible frame belongs to the utterance.
        if owner in {PlaybackOwner.SCRIPTED, PlaybackOwner.MANUAL}:
            self.advance_manual(app, now_ms, motion_ms=motion_ms)
        elif owner is PlaybackOwner.WANDER:
            self.advance_wander(app, now_ms, delta_seconds)
        elif self._visible_speech is None:
            self.render_base(app, now_ms)
        elif owner is PlaybackOwner.BASE:
            idle = app.catalog.idle_action_for(app._current_form())
            elapsed = self.adjusted_time(app, now_ms) - self.timeline.started_ms
            self._preload_hidden_frame(app, idle, app.catalog.spec(idle).frame_index_at(elapsed))
        if loop := self._visible_speech:
            self._render_speaking(app, loop, now_ms)

    def _timeline_owner(self, app: PetRuntime) -> PlaybackOwner:
        if self.showcase_active and app.wander_target is not None:
            return PlaybackOwner.WANDER
        return self.frame_owner(
            self.behavior.mode,
            fixed_look=self.fixed_look_degrees is not None and app.catalog.supports_gaze_for(app._current_form()),
            wander_target=app.wander_target is not None,
        )

    def next_frame_delay_ms(
        self, app: PetRuntime, now_ms: int, *, motion_samples: list[int] | None = None,
    ) -> int:
        """Return a media boundary, optionally collecting earlier geometry samples."""
        owner = self._timeline_owner(app)
        if owner is PlaybackOwner.SUSPENDED:
            return 250
        if loop := self._visible_speech:
            mouth_active, active_speech_ms = app.voice.speech_visual_state(loop.token, now_ms)
            if mouth_active:
                voice_delay = max(
                    4, app.catalog.spec(loop.action).ms_until_next_frame(active_speech_ms)
                )
            else:
                voice_delay = 25
            if owner in {PlaybackOwner.BASE, PlaybackOwner.FIXED_LOOK}:
                return voice_delay
            return max(4, min(voice_delay, self._timeline_delay_ms(app, owner, now_ms, motion_samples)))
        return self._timeline_delay_ms(app, owner, now_ms, motion_samples)

    def _timeline_delay_ms(
        self, app: PetRuntime, owner: PlaybackOwner, now_ms: int, motion_samples: list[int] | None = None,
    ) -> int:
        if owner in {PlaybackOwner.SUSPENDED, PlaybackOwner.FIXED_LOOK}:
            return 250
        motion = app._motion
        definition = None
        if owner is PlaybackOwner.BASE:
            if self.live_gaze_active:
                return 250 if self._gaze_settled else 16
            action = app.catalog.idle_action_for(app._current_form())
            spec = app.catalog.spec(action)
            if spec.loops is not None:
                spec = replace(spec, loops=None)
        elif owner is PlaybackOwner.WANDER:
            action = self.timeline.action
            spec = app.catalog.spec(action)
            if motion.phase not in {"takeoff", "land"} and motion.action is not None:
                definition = app.catalog.definition(motion.action)
                spec = app.catalog.spec(motion.action)
                if definition.role is ActionRole.MOVE and spec.loops is not None:
                    # Travel ends at the destination even for a one-cycle authored run.
                    spec = replace(spec, loops=None)
                elif self.showcase_active and spec.loops is None and definition.role is ActionRole.BURST_MOVE:
                    spec = replace(spec, loops=1)
            elif self.showcase_active and spec.loops is None:
                spec = replace(spec, loops=1)
        elif owner is PlaybackOwner.MANUAL:
            action = self.behavior.current_action
            if action is None:
                return 16
            definition = app.catalog.definition(action)
            spec = self._manual_spec(app, definition)
        else:
            action = self.behavior.current_action
            if app._runtime_hold_until_ms is not None:
                remaining = app._runtime_hold_until_ms - now_ms
                return max(1, remaining) if remaining > 0 else max(1, self._form_boundary_click_delay(app))
            if action is None:
                return 16
            if app.multiform.transition_overlay is None:
                definition = app.catalog.definition(action)
            spec = _scripted_spec(app.catalog.spec(self.timeline.action), app.multiform)

        elapsed = self.adjusted_time(app, now_ms) - self.timeline.started_ms
        animation_end = spec.cycle_ms * spec.loops if spec.loops is not None else None
        if animation_end is not None and elapsed >= animation_end:
            # During a clip's hold the last pose is stationary.
            finish = animation_end + spec.hold_ms
            if elapsed >= finish:
                if owner is PlaybackOwner.SCRIPTED:
                    return max(16, self._form_boundary_click_delay(app))
                return 16
            return self._delay_to_source_time(app, now_ms, finish)

        pose_spec, pose_elapsed = spec, elapsed
        if owner is PlaybackOwner.SCRIPTED and action != self.timeline.action:
            pose_spec = app.catalog.spec(action)
            pose_elapsed = elapsed * pose_spec.cycle_ms // spec.cycle_ms
        pose_deadline = pose_elapsed + pose_spec.ms_until_next_frame(pose_elapsed)
        source_deadline = (
            pose_deadline if pose_spec is spec
            else math.ceil(pose_deadline * spec.cycle_ms / pose_spec.cycle_ms)
        )
        if animation_end is not None and source_deadline == animation_end:
            source_deadline += spec.hold_ms
        delay = self._delay_to_source_time(app, now_ms, source_deadline)
        if definition is not None and definition.role is ActionRole.BURST_MOVE:
            start, end = app._motion.burst_travel_times(pose_spec, definition)
            moving = start <= pose_elapsed < end
        else:
            moving = definition is not None and definition.role is ActionRole.MOVE
        if moving:
            sample = motion_delay_ms(app, self.timeline.started_ms, now_ms, delay)
            if motion_samples is None:
                return sample
            motion_samples.append(sample)
        return delay

    def _delay_to_source_time(self, app: PetRuntime, now_ms: int, source_ms: int) -> int:
        speed = self.speed_multiplier(app)
        # Use the first tick that maps to this boundary under adjusted_time's rounding.
        elapsed = math.floor((source_ms - self._clock_source - 0.5) * speed)
        if round(self._clock_source + elapsed / speed) < source_ms:
            elapsed += 1
        deadline = self._clock_wall + elapsed
        return max(1, deadline - now_ms)

    def _manual_spec(self, app: PetRuntime, definition: PetActionDefinition) -> AnimationSpec:
        spec = app.catalog.spec(definition.action_id)
        if spec.loops is None and (
            self._preview_clip or self.showcase_active or definition.role is ActionRole.MOVE
        ):
            return replace(spec, loops=1)
        return spec

    def _can_wander(self, app: PetRuntime) -> bool:
        return (
            (self.behavior.mode is BehaviorMode.WANDER or self.showcase_active)
            and self.fixed_look_degrees is None
            and (app.wander_target is not None or app._motion.can_wander(app))
            and not app._shut_down
        )

    def begin_wander(self, app: PetRuntime) -> None:
        motion = app._motion
        if self.showcase_active or not self._can_wander(app) or motion.target is not None:
            return
        if app.voice.busy:
            self.schedule_wander(app)
            return
        app.window.cancel_pending_click()
        _, _, distance_ratio = _WANDER_PROFILES.get(
            app._settings.wander_intensity, _WANDER_PROFILES["standard"]
        )
        if not motion.plan(app, distance_ratio):
            self._show_wander_idle(app, app._now_ms())
            self.schedule_wander(app)
            return
        action = motion.action
        assert action is not None
        takeoff = transition_action(app.catalog, action, "takeoff")
        app.voice.retire_visual()
        phase = "takeoff" if takeoff is not None else "travel"
        self._start_wander_clip(app, takeoff or action, phase)

    def _prefetch_wander_next_action(
        self, app: PetRuntime, next_action: ActionKey
    ) -> None:
        if self._prefetched_wander_phase_action == next_action:
            return
        self._prefetched_wander_phase_action = next_action
        prefetch = getattr(app, "_prefetch_action_opening", None)
        if callable(prefetch):
            prefetch(next_action)
            return
        queue_rows = getattr(app, "_queue_action_rows", None)
        if callable(queue_rows):
            queue_rows(next_action, 0, app._effects_quality())

    def _start_wander_clip(
        self,
        app: PetRuntime,
        action: ActionKey,
        phase: str,
    ) -> None:
        if not self._can_wander(app) or app.wander_target is None:
            return

        def start() -> None:
            initial = app._motion.phase is None
            app._motion.phase = phase
            self._prefetched_wander_phase_action = None
            self._show_wander_frame(app, action, 0, synchronous=True)
            if self.showcase_active and app._motion.position is not None:
                self._move_showcase_body(app, app._motion.position)
            app.window.flush_opening_pose()
            if app._shut_down or app._paused_idle_frame is not None:
                return
            self.last_tick_ms = app._motion_time_ms()
            started_ms = int(self.last_tick_ms)
            self.start(action, started_ms)
            if initial and app._motion.action is not None:
                self.last_action_played_ms[app._motion.action] = started_ms
            if phase == "takeoff" and app._motion.action is not None and app._motion.action != action:
                self._prefetch_wander_next_action(app, app._motion.action)

        app._start_when_ready(action, PlaybackOwner.WANDER, start)

    def _show_wander_frame(
        self, app: PetRuntime, action: ActionKey, index: int, *, synchronous: bool = False,
    ) -> bool:
        if self._visible_speech is None:
            return app._show_action_frame(action, index, synchronous=synchronous) is not False
        self._preload_hidden_frame(app, action, index)
        return True

    def _show_wander_idle(self, app: PetRuntime, now_ms: int) -> None:
        app.window.snap_motion_origin()
        idle = app.catalog.idle_action_for(app._current_form())
        # Landing can enqueue another action before the next timer tick.
        # Start an already complete idle sheet on its first presentation so
        # it keeps moving even while the foreground reader opens that action.
        clocked = (self._visible_speech is None and not self.showcase_active and app._in_playback_tick
                   and app.window.hardware_accelerated and app.window.can_resume_idle(idle, app._effects_quality()))
        if clocked:
            self.start(idle, max(now_ms, app._now_ms()))
            self.adjusted_time(app, self.timeline.started_ms)
            ready = app._show_action_frame(idle, 0, loop=True) is not False
        else:
            ready = self._show_wander_frame(app, idle, 0)
        if not ready:
            prepared = app._default_idle_frame
            if prepared.identity == app.catalog.frame_request_key(idle, 0, app._effects_quality()):
                app._show_frame(prepared)
                ready = True
        if ready and self._visible_speech is None:
            app.window.flush_opening_pose()
        if not clocked:
            self.start(idle, max(now_ms, app._now_ms()))

    def advance_wander(self, app: PetRuntime, now_ms: int, delta_seconds: float) -> None:
        if not self._can_wander(app) or app.wander_target is None:
            return
        motion = app._motion
        target, area, action = motion.target, motion.area, motion.action
        assert target is not None
        if area is None or action is None or motion.direction == 0:
            self.interrupt_wander(app, reschedule=True)
            return
        adjusted_now = self.adjusted_time(app, now_ms)
        if motion.phase in {"takeoff", "land"}:
            transition = self.timeline.action
            spec = app.catalog.spec(transition)
            if self.showcase_active and spec.loops is None:
                spec = replace(spec, loops=1)
            step = self.timeline.advance(adjusted_now, spec)
            self._show_wander_frame(app, transition, step.frame_index)
            if motion.phase == "land":
                motion.target = target = clamp_position(target, app._pet_size(), area)
            if self.showcase_active and motion.position is not None:
                self._move_showcase_body(app, motion.position)
            if step.finished and motion.phase == "takeoff":
                self._start_wander_clip(app, action, "travel")
            elif step.finished:
                self.finish_wander(app, now_ms, target)
            return

        definition = app.catalog.definition(action)
        spec = app.catalog.spec(action)
        if self.showcase_active and spec.loops is None and definition.role is ActionRole.BURST_MOVE:
            spec = replace(spec, loops=1)
        elapsed_ms = max(0, adjusted_now - self.timeline.started_ms)
        burst_step = (
            self.timeline.advance(adjusted_now, spec) if definition.role is ActionRole.BURST_MOVE else None
        )
        index = burst_step.frame_index if burst_step is not None else spec.frame_index_at(elapsed_ms)
        pose_ready = self._show_wander_frame(app, action, index)
        if burst_step is not None and not pose_ready:
            return
        current = motion.position or app._pet_position()
        position = motion.travel_position(
            app, current, target, area, definition, elapsed_ms, delta_seconds
        )
        target = motion.target
        motion.position = position
        if self.showcase_active:
            self._move_showcase_body(app, position)
        else:
            app._move_window(position)
        arrived = (
            burst_step.finished
            if burst_step is not None
            else position == target
        )
        if not arrived:
            land = transition_action(app.catalog, action, "land")
            if land is not None and self._prefetched_wander_phase_action != land:
                remaining = math.hypot(target.x - position.x, target.y - position.y)
                if remaining <= max(120.0, movement_speed(app) * 0.8):
                    self._prefetch_wander_next_action(app, land)
            return
        land = transition_action(app.catalog, action, "land")
        if land is not None:
            motion.target = position
            self._start_wander_clip(app, land, "land")
        else:
            self.finish_wander(app, now_ms, motion.target)

    @staticmethod
    def _move_showcase_body(app: PetRuntime, position: Point) -> None:
        area = app._motion.area
        assert area is not None
        size = app._pet_size()
        # The window origin is integral even if the scaled body origin is fractional.
        current = app._pet_position()
        x = current.x + min(
            max(round(position.x - current.x), math.ceil(area.x - current.x)),
            math.floor(max(area.x, area.x + area.width - size.width) - current.x),
        )
        y = current.y + min(
            max(round(position.y - current.y), math.ceil(area.y - current.y)),
            math.floor(max(area.y, area.y + area.height - size.height) - current.y),
        )
        app._move_window(Point(x, y))

    def finish_wander(self, app: PetRuntime, now_ms: int, target: Point | None) -> None:
        if target is None or not self._can_wander(app) or app.wander_target != target:
            return
        action = app._motion.action
        burst = action is not None and app.catalog.definition(action).role is ActionRole.BURST_MOVE
        if self.showcase_active:
            self._move_showcase_body(app, target)
            app._motion.reset()
            self._prefetched_wander_phase_action = None
            self._show_wander_idle(app, now_ms)
            self._advance_showcase(app)
            return
        app._move_window(target)
        app._motion.reset()
        self._prefetched_wander_phase_action = None
        self._show_wander_idle(app, now_ms)
        if app.window.body_click_pending:
            self.schedule_wander(app)
            self.schedule_autonomous(app)
            return
        offer = self.try_due_form_switch(app, now_ms)
        if offer is not None:
            if not offer:
                self.schedule_wander(app)
            return
        if (
            not burst and app._settings.autonomous_actions_enabled and not app.voice.busy
            and app._rng.random() < 0.35
        ):
            app.trigger_action(ActionId.RANDOM, manual=False)
        else:
            self.schedule_wander(app)
            self.schedule_autonomous(app)

    def schedule_wander(self, app: PetRuntime) -> None:
        if (not self.showcase_active and app._settings.wander_enabled
                and self._can_wander(app) and app.wander_target is None):
            minimum, maximum, _ = _WANDER_PROFILES.get(
                app._settings.wander_intensity, _WANDER_PROFILES["standard"]
            )
            app.wander_timer.start(app._rng.randint(minimum, maximum))

    def interrupt_wander(self, app: PetRuntime, *, reschedule: bool) -> bool:
        motion = app._motion
        was_active = motion.target is not None or motion.direction != 0
        app.wander_timer.stop()
        motion.reset()
        self._prefetched_wander_phase_action = None
        if was_active and self._can_wander(app):
            self._show_wander_idle(app, app._now_ms())
        if app._pending_playback is PlaybackOwner.WANDER:
            app._cancel_playback_preload()
        if reschedule:
            self.schedule_wander(app)
            self.schedule_autonomous(app)
        return was_active

    def advance_manual(self, app: PetRuntime, now_ms: int, *, motion_ms: float | None = None) -> None:
        if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE:
            self.advance_runtime(app, now_ms, motion_ms=motion_ms)
            return
        action = self.behavior.current_action
        if action is None:
            self.resume_base(app)
            return
        definition = app.catalog.definition(action)
        playback_spec = self._manual_spec(app, definition)
        adjusted_now = self.adjusted_time(app, now_ms)
        step = self.timeline.advance(adjusted_now, playback_spec)
        pose_ready = True
        if self._visible_speech is None:
            effect = app.catalog.form_transition_effect
            overlay = None
            if self._preview_clip and effect is not None and action == effect.action:
                form = app._current_form()
                overlay = (form, form)
            pose_ready = app._show_action_frame(
                action, step.frame_index, overlay=overlay,
                loop=playback_spec.loops != 1 and not step.finished,
            )
        else:
            self._preload_hidden_frame(app, action, step.frame_index)
        if definition.role is ActionRole.BURST_MOVE:
            if pose_ready is False:
                return
            elapsed_ms = max(0, adjusted_now - self.timeline.started_ms)
            app._motion.advance_manual_burst(app, elapsed_ms, definition)
        elif definition.role is ActionRole.MOVE:
            self._advance_move(app, definition.direction, playback_spec,
                               now_ms if motion_ms is None else motion_ms, step.finished)
        if not step.finished and playback_spec.loops is not None:
            total_ms = playback_spec.cycle_ms * playback_spec.loops
            remaining_ms = total_ms - max(0, adjusted_now - self.timeline.started_ms)
            if remaining_ms <= 500:
                self._prefetch_return_idle(app, action)
        if step.finished:
            self._prefetched_return_idle_token = None
            self._reset_runtime_movement(app, snap=True)
            self.behavior.manual_finished()
            if self.showcase_active:
                self._advance_showcase(app)
                return
            self.resume_base(app)

    def _prefetch_return_idle(self, app: PetRuntime, action: ActionKey) -> None:
        token = (action, self.timeline.started_ms)
        if self._prefetched_return_idle_token == token:
            return
        self._prefetched_return_idle_token = token
        prefetch = getattr(app, "_prefetch_action_opening", None)
        idle_for = getattr(app.catalog, "idle_action_for", None)
        current_form = getattr(app, "_current_form", None)
        if not (callable(prefetch) and callable(idle_for) and callable(current_form)):
            return
        idle = idle_for(current_form())
        if idle == action:
            return
        if restore := getattr(app, "_restore_wide_residents", None):
            restore()
        prefetch(idle, row_count=3, pin_resident=True)

    def advance_runtime(self, app: PetRuntime, now_ms: int, *, motion_ms: float | None = None) -> None:
        controller = app.multiform
        action = self.behavior.current_action
        if action is None:
            app._hard_cancel_runtime()
            self.resume_base(app)
            return
        if app._runtime_hold_until_ms is not None:
            if self._visible_speech is None:
                last_index = app.catalog.spec(action).frame_count - 1
                app._show_action_frame(action, last_index, overlay=controller.transition_overlay, loop=False)
            if now_ms < app._runtime_hold_until_ms:
                return
            self.finish_runtime_clip(app, now_ms)
            return

        spec = _scripted_spec(app.catalog.spec(self.timeline.action), controller)
        definition = app.catalog.definition(action)
        overlay = controller.transition_overlay
        step, elapsed_ms = self._runtime_step(app, action, now_ms, spec)
        pose_ready = True
        if self._visible_speech is None:
            pose_ready = app._show_action_frame(
                action, step.frame_index, overlay=overlay,
                loop=not step.finished and (spec.loops != 1 or app._runtime_repeat_remaining > 1),
            )
        else:
            hidden = app.catalog.form_transition_effect.action if overlay is not None else action
            self._preload_hidden_frame(app, hidden, step.frame_index)
        if overlay is None and definition.role is ActionRole.BURST_MOVE:
            if pose_ready is False:
                return
            app._motion.advance_manual_burst(app, elapsed_ms, definition)
        elif overlay is None and definition.role is ActionRole.MOVE and definition.direction:
            self._advance_move(app, definition.direction, spec,
                               now_ms if motion_ms is None else motion_ms, step.finished)
        if not step.finished:
            if spec.loops is not None and app._runtime_repeat_remaining <= 1:
                total_ms = spec.cycle_ms * spec.loops
                remaining_ms = total_ms - max(0, elapsed_ms)
                if remaining_ms <= 500:
                    self._prefetch_return_idle(app, action)
            return
        self._prefetched_return_idle_token = None
        self._reset_runtime_movement(app, snap=True)
        if app._runtime_repeat_remaining > 1:
            app._runtime_repeat_remaining -= 1
            self._start_runtime_action(app, self.timeline.action, action, manual=self.action_audio_manual)
            return
        if app._runtime_step_hold_ms > 0:
            app._runtime_hold_until_ms = now_ms + round(
                app._runtime_step_hold_ms * self.speed_multiplier(app)
            )
            return
        self.finish_runtime_clip(app, now_ms)

    def _start_move_clock(self, app: PetRuntime) -> int:
        # The timeline stores whole milliseconds. Keep the fraction for the first motion step.
        started = app._motion_time_ms()
        self._move_start_fraction_ms = started - int(started)
        return int(started)

    def _advance_move(
        self, app: PetRuntime, direction: int, spec: AnimationSpec, now_ms: float,
        finished: bool,
    ) -> None:
        elapsed = max(0, now_ms - self.timeline.started_ms - self._move_start_fraction_ms)
        if spec.loops is not None:
            # Geometry travels in wall time. Only the remaining source time
            # changes duration when the playback rate changes.
            end = self._move_end_ms
            if end is None:
                end = self._clock_wall - self.timeline.started_ms + (
                    spec.cycle_ms * spec.loops - self._clock_source
                ) * self.speed_multiplier(app)
            elapsed = end if finished else min(end, elapsed)
        delta_ms = elapsed - self._move_elapsed_ms
        if delta_ms > 0:
            self._move_elapsed_ms = elapsed
            self._move_remainder_x = app._motion.advance_horizontal_move(
                app, direction, delta_ms / 1000.0, self._move_remainder_x
            )

    def _runtime_step(
        self, app: PetRuntime, action: ActionKey, now_ms: int, spec: AnimationSpec
    ) -> tuple[PlaybackStep, int]:
        adjusted_now = self.adjusted_time(app, now_ms)
        elapsed_ms = adjusted_now - self.timeline.started_ms
        step = self.timeline.advance(adjusted_now, spec)
        if action == self.timeline.action:
            return step, elapsed_ms

        # The sequence keeps its authored duration even if its mirror is a loop.
        performed = app.catalog.spec(action)
        performed_elapsed = elapsed_ms * performed.cycle_ms // spec.cycle_ms
        if spec.loops is not None and elapsed_ms >= spec.cycle_ms * spec.loops:
            index = performed.frame_count - 1
        else:
            index = performed.frame_index_at(performed_elapsed)
        return PlaybackStep(index, step.finished), performed_elapsed

    @staticmethod
    def _form_boundary_click_delay(app: PetRuntime) -> int:
        if app.multiform.natural_form_boundary and not (
            app.multiform.playing_resident and app.holding_form_for_song
        ):
            return app.window.click_retry_delay_ms
        return 0

    def finish_runtime_clip(self, app: PetRuntime, now_ms: int) -> None:
        # The captured hit still belongs to this form. Leave the completed
        # clip and its residence deadline intact until the click is resolved.
        if self._form_boundary_click_delay(app):
            return
        if app.multiform.playing_resident:
            app._retry_form_track_restore(resident_boundary=True)
        app._runtime_hold_until_ms = None
        speed = self.speed_multiplier(app)

        def duration(action: ActionKey) -> int:
            return math.ceil(_configured_action_duration_ms(app.catalog.spec(action)) * speed)

        app.multiform.set_automatic_switch_mode(app._settings.form_switch_mode)
        command = app.multiform.action_finished(
            now_ms, duration, defer_exit=app.holding_form_for_song
        )
        self.execute_runtime_command(app, command, finished_action=self.timeline.action)

    def speed_multiplier(self, app: PetRuntime) -> float:
        return _ANIMATION_SPEED.get(app._settings.animation_speed, 1.0)

    def idle_clock(self, app: PetRuntime) -> IdleClock | None:
        """Project the current speed segment onto the desktop compositor's clock."""
        if self._clock_start != self.timeline.started_ms or self._clock_speed is None:
            return None
        stretch = self._clock_speed
        origin = self._clock_wall - self._clock_source * stretch
        current = self._idle_clock
        if current is not None and current.origin_ms == origin and current.stretch == stretch:
            return current

        from time import perf_counter_ns

        from ._dcomp_idle import IdleClock

        # A delayed clock sample must not become a persistent phase error.
        before = perf_counter_ns()
        wall = app._now_ms()
        after = perf_counter_ns()
        if after - before >= 1_000_000:
            return None
        self._idle_clock = IdleClock(origin, stretch, wall, (before + after) // 2)
        return self._idle_clock

    def _reset_clock(self, started_ms: int) -> None:
        self._clock_start = self._clock_wall = started_ms
        self._clock_source = 0.0
        self._clock_speed = None
        self._idle_clock = None
        self._move_end_ms = None

    def speed_changed(self, app: PetRuntime, previous: str, now_ms: int) -> None:
        # The first speed change can precede the first frame callback.
        if self._clock_start != self.timeline.started_ms:
            self._reset_clock(self.timeline.started_ms)
        old = _ANIMATION_SPEED.get(previous, 1.0)
        self._clock_speed = old
        self.adjusted_time(app, now_ms)
        # A sequence step's extra hold has its own wall-time deadline.
        until = app._runtime_hold_until_ms
        if until is not None and until > now_ms:
            app._runtime_hold_until_ms = now_ms + round((until - now_ms) / old * self.speed_multiplier(app))

    def adjusted_time(self, app: PetRuntime, now_ms: int) -> int:
        if self._clock_start != self.timeline.started_ms:
            self._reset_clock(self.timeline.started_ms)
        speed = self.speed_multiplier(app)
        elapsed = max(0, now_ms - self._clock_wall)
        if self._clock_speed is not None and speed != self._clock_speed:
            # A speed command may be the first callback inside the final hold.
            # Save the endpoint using the segment that actually crossed it.
            if self._move_end_ms is None:
                spec = app.catalog.spec(self.timeline.action)
                remaining = (spec.cycle_ms * (spec.loops or 1) - self._clock_source) * self._clock_speed
                if 0 <= remaining <= elapsed:
                    self._move_end_ms = self._clock_wall - self.timeline.started_ms + remaining
            # Integrate the old segment exactly once, retaining fractional ms.
            self._clock_source += elapsed / self._clock_speed
            self._clock_wall += elapsed
            elapsed = 0
        self._clock_speed = speed
        return self.timeline.started_ms + round(self._clock_source + elapsed / speed)

    def request_fixed_look(self, app: PetRuntime, degrees: float) -> None:
        current_form = app._current_form()
        self.cancel_showcase(app)
        if self.behavior.mode is BehaviorMode.MANUAL_ACTION or app._pending_playback is PlaybackOwner.MANUAL:
            if app._pending_playback is PlaybackOwner.MANUAL:
                app._cancel_playback_preload()
            self._preview_clip = False
            self._reset_runtime_movement(app, snap=False)
            self.behavior.manual_finished()
            self.start(app.catalog.idle_action_for(current_form), app._now_ms())
            app._stop_action_audio()
        app._interrupt_wander(reschedule=False)
        self.fixed_look_degrees = degrees
        self.behavior.request_gaze(degrees)
        app._sync_animation_timer_pacing()
        if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE or self._visible_speech is not None:
            return
        if app.catalog.supports_gaze_for(current_form):
            frame = app._nearest_rendered_look_frame(degrees)
            if frame is not None:
                app._show_frame(frame)
        else:
            self.render_base(app, app._now_ms())

    def gaze_tick(
        self,
        app: PetRuntime,
        cursor: QPoint,
        cursor_angle: Callable[..., float | None],
    ) -> None:
        # Local refresh also covers direct ticks. The host owns cross-pet routing.
        app._presentation.refresh_hover_snapshot(cursor)
        now_ms = app._now_ms()
        cursor_moved = cursor != self.last_cursor_position
        if cursor_moved:
            self.last_cursor_position = QPoint(cursor)
            self.last_cursor_move_ms = now_ms
            if not self.showcase_active and self.gaze_delays_autonomous(app):
                self.schedule_autonomous(app)
        if self.showcase_active or self.fixed_look_degrees is not None:
            return
        if (
            not app.catalog.supports_gaze_for(app._current_form())
            or not app._settings.gaze_enabled
        ):
            self.live_gaze_active = False
            self._gaze_settled = False
            self.gaze_smoother.reset()
            self.behavior.request_gaze(None)
            return

        gaze_active = (
            app._settings.gaze_mode == "always"
            or now_ms - self.last_cursor_move_ms < _CURSOR_STILL_MS
        )
        if not gaze_active:
            if self.live_gaze_active or self.behavior.gaze_degrees is not None:
                owns_playback = self.behavior.mode is BehaviorMode.GAZE
                self.live_gaze_active = False
                self._gaze_settled = False
                self.gaze_smoother.reset()
                self.behavior.request_gaze(None)
                if owns_playback:
                    self.start(
                        app.catalog.idle_action_for(app._current_form()), now_ms
                    )
                    self.render_current_frame(app)
                    app._sync_animation_timer_pacing()
                    app._schedule_wander()
                    self.schedule_autonomous(app)
            return
        if self.behavior.mode in {
            BehaviorMode.MANUAL_ACTION,
            BehaviorMode.SCRIPTED_SEQUENCE,
            BehaviorMode.DRAGGING,
            BehaviorMode.SHUTTING_DOWN,
        }:
            return

        activating_gaze = not self.live_gaze_active
        was_settled = self._gaze_settled
        if (cursor_moved or activating_gaze) and (
            self.behavior.mode is BehaviorMode.WANDER
            or app.wander_target is not None
            or app.wander_timer.isActive()
        ):
            app._interrupt_wander(reschedule=False)
        self.live_gaze_active = True
        body = app.window.body_global_rect()
        gaze_x_ratio, gaze_y_ratio = app.catalog.gaze_anchor_ratio
        center_x = body.left() + body.width() * gaze_x_ratio
        center_y = body.top() + body.height() * gaze_y_ratio
        direction = cursor_angle(
            cursor.x() - center_x,
            cursor.y() - center_y,
            dead_zone=24 * getattr(app, "scale_percent", app._settings.scale_percent) / 100.0,
        )
        previous_gaze = self.behavior.gaze_degrees
        smoothed = self.gaze_smoother.update(direction, now_ms)
        new_gaze = 0.0 if smoothed is None else smoothed
        self.behavior.request_gaze(new_gaze)
        settled = (
            not cursor_moved
            and not activating_gaze
            and new_gaze == previous_gaze
            and (
                direction is None
                or (
                    smoothed is not None
                    and abs((direction - smoothed + 180) % 360 - 180) < 0.1
                )
            )
        )
        self._gaze_settled = settled
        if activating_gaze or (was_settled and not settled):
            app._sync_animation_timer_pacing()

    def render_base(self, app: PetRuntime, now_ms: int, *, synchronous: bool = False) -> None:
        if self._visible_speech is not None:
            return
        if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE and self.behavior.current_action is not None:
            self._render_runtime_frame(app, self.behavior.current_action, now_ms)
            return
        current_form = app._current_form()
        supports_gaze = app.catalog.supports_gaze_for(current_form)
        if self.fixed_look_degrees is not None and supports_gaze:
            app._show_action_frame(*app._nearest_look_pose(self.fixed_look_degrees))
            return
        if (
            supports_gaze
            and self.behavior.mode is BehaviorMode.GAZE
            and self.behavior.gaze_degrees is not None
        ):
            app._show_action_frame(*app._nearest_look_pose(self.behavior.gaze_degrees))
            return
        idle = app.catalog.idle_action_for(current_form)
        spec = app.catalog.spec(idle)
        if spec.loops is not None:
            spec = replace(spec, loops=None)
        step = self.timeline.advance(self.adjusted_time(app, now_ms), spec)
        if self.timeline.action != idle:
            self.start(idle, now_ms)
            step = self.timeline.advance(now_ms, spec)
        app._show_action_frame(idle, step.frame_index, loop=spec.loops is None,
                               synchronous=synchronous and not app.catalog.streams_action(idle))

    def _render_runtime_frame(
        self, app: PetRuntime, action: ActionKey, now_ms: int
    ) -> None:
        if app._runtime_hold_until_ms is not None:
            index = app.catalog.spec(action).frame_count - 1
        else:
            spec = _scripted_spec(app.catalog.spec(self.timeline.action), app.multiform)
            step, _ = self._runtime_step(app, action, now_ms, spec)
            index = step.frame_index
        app._show_action_frame(action, index, overlay=app.multiform.transition_overlay)

    def render_current_frame(self, app: PetRuntime) -> None:
        if loop := self._visible_speech:
            self._render_speaking(app, loop, app._now_ms())
            return
        if app._pending_playback is not None:
            return
        app._presentation.displayed_frame = None
        now_ms = app._now_ms()
        if (
            self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
            and self.behavior.current_action is not None
        ):
            self._render_runtime_frame(app, self.behavior.current_action, now_ms)
            return
        if (
            self.fixed_look_degrees is not None
            or self.behavior.mode is BehaviorMode.GAZE
            or (self.behavior.current_action is None and app.wander_target is None)
        ):
            self.render_base(app, now_ms)
            return
        action = self.timeline.action
        if action in app.catalog.action_ids:
            step = self.timeline.advance(
                self.adjusted_time(app, now_ms),
                app.catalog.spec(action),
            )
            app._show_action_frame(action, step.frame_index)
        else:
            self.render_base(app, now_ms)

    def _needs_form_opening(self, app: PetRuntime) -> bool:
        if (not app._started or app.catalog.pack_tier != "uhd" or app._visual_suspended
                or app._paused_idle_frame is not None or app._preview_scale_percent is not None
                or self.fixed_look_degrees is not None or self._visible_speech is not None
                or self.behavior.mode not in (BehaviorMode.IDLE, BehaviorMode.WANDER)):
            return False
        idle = app.catalog.idle_action_for(app._current_form())
        frame = app.window.current_frame
        return (frame is not None and frame.identity[1] != idle and app.catalog.streams_action(idle))

    def resume_base(self, app: PetRuntime) -> None:
        self._preview_clip = False
        now = app._now_ms()
        self.start(app.catalog.idle_action_for(app._current_form()), now)
        self.render_base(app, now, synchronous=True)
        if self.behavior.mode is BehaviorMode.WANDER:
            app._schedule_wander()
        self.schedule_autonomous(app)
        app._sync_animation_timer_pacing()
        app._retry_form_track_restore()

    def autonomous_eligible(self, app: PetRuntime) -> bool:
        return (
            not app._shut_down
            and self.behavior.mode in {BehaviorMode.IDLE, BehaviorMode.GAZE}
            and self.behavior.current_action is None
            and self.fixed_look_degrees is None
            and not self.showcase_active
            and app._settings.autonomous_actions_enabled
            and not app._settings.wander_enabled
            and not (
                app._settings.gaze_enabled
                and app._settings.gaze_mode == "always"
                and app.catalog.supports_gaze_for(app._current_form())
            )
            and bool(self._interaction_weights(app, manual=False))
        )

    def gaze_delays_autonomous(self, app: PetRuntime) -> bool:
        return (
            app._settings.gaze_enabled
            and app._settings.gaze_mode == "active"
            and app.catalog.supports_gaze_for(app._current_form())
        )

    def form_switch_eligible(self, app: PetRuntime) -> bool:
        controller = app.multiform
        form = app._current_form()
        return (
            app._settings.auto_form_switch_enabled
            and (
                controller.idle_exit_deadline_ms is not None
                or app.form_autoplay.next_deadline_ms(form) is not None
                or (
                    not controller.peer_rotation and not controller.uses_weighted_rotation
                    and form != app.catalog.default_form and bool(app.form_autoplay.candidates)
                )
            )
            and not controller.busy
            and self.behavior.current_action is None
            and self.behavior.mode not in {
                BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN,
            }
            and self.fixed_look_degrees is None
            and not self.showcase_active
            and not app._shut_down
        )

    def try_due_form_switch(self, app: PetRuntime, now_ms: int) -> bool | None:
        """Return whether an offer started, or None when nothing was offered."""
        if (app.window.body_click_pending or app.voice.busy or app.holding_form_for_song
                or not self.form_switch_eligible(app)):
            return None
        controller = app.multiform
        if app.wander_target is None:
            if controller.uses_weighted_rotation:
                switch_mode = app._settings.form_switch_mode
                controller.set_automatic_switch_mode(switch_mode)
                command = controller.request_due_weighted_switch(now_ms)
                if command is not None:
                    return app._play_form_request(command, instant=switch_mode == "instant")
            elif controller.peer_rotation:
                command = controller.request_due_peer_switch(now_ms)
                if command is not None:
                    return app._play_form_request(command, instant=False)
        scheduler = app.form_autoplay
        form = app._current_form()
        bucket_deadline = scheduler.next_deadline_ms(form)
        if (
            not controller.peer_rotation and not controller.uses_weighted_rotation
            and form != app.catalog.default_form
        ):
            deadline = controller.idle_exit_deadline_ms
            if deadline is None and bucket_deadline is None:
                deadline = scheduler.next_deadline_ms()
            if deadline is not None and deadline <= now_ms and app.wander_target is None:
                command = controller.request_restore(now_ms, manual=False)
                if command is not None:
                    self.execute_runtime_command(app, command)
                    scheduler.reset(now_ms)
                    self.schedule_autonomous(app)
                    return True
            if deadline is not None and deadline <= now_ms and controller.idle_exit_deadline_ms is None:
                scheduler.defer(now_ms)
        candidate = scheduler.choose_due(
            now_ms,
            app._current_form(),
            app._rng,
            is_wandering=app.wander_target is not None,
            always_gaze=False,
            sequence_active=controller.busy,
            autonomous_enabled=True,
        )
        if candidate is not None:
            started = app.trigger_transformation(candidate.key, manual=False)
            if started:
                self.schedule_autonomous(app)
            else:
                # Leave the unconsumed deadline in place but avoid polling every millisecond.
                app.autonomous_timer.start(scheduler.DEFER_DELAY_MS)
            return started
        if bucket_deadline is not None and bucket_deadline <= now_ms:
            scheduler.defer(now_ms)
        return None

    def schedule_autonomous(self, app: PetRuntime) -> None:
        auton_ok = self.autonomous_eligible(app)
        form_ok = self.form_switch_eligible(app)
        if not auton_ok and not form_ok:
            app.autonomous_timer.stop()
            return
        now_ms = app._now_ms()
        delays: list[int] = []
        if auton_ok:
            if self.gaze_delays_autonomous(app):
                activity_delay = max(
                    0, _CURSOR_STILL_MS - (now_ms - self.last_cursor_move_ms)
                )
            else:
                if self.autonomous_not_before_ms <= now_ms:
                    self.autonomous_not_before_ms = now_ms + app._rng.randint(
                        _AUTONOMOUS_MIN_DELAY_MS, _AUTONOMOUS_MAX_DELAY_MS
                    )
                activity_delay = 0
            cooldown_delay = max(0, self.autonomous_not_before_ms - now_ms)
            delays.append(max(1, activity_delay, cooldown_delay))
        if form_ok and not app.holding_form_for_song:
            residence_deadline = app.multiform.idle_exit_deadline_ms
            bucket_deadline = app.form_autoplay.next_deadline_ms(app._current_form())
            if residence_deadline is None and not app.multiform.peer_rotation and not app.multiform.uses_weighted_rotation:
                bucket_deadline = bucket_deadline or app.form_autoplay.next_deadline_ms()
            if app.wander_target is not None and residence_deadline is not None:
                # Wander completion checks the pending residence deadline.
                residence_deadline = None
            deadline = min(
                (due for due in (residence_deadline, bucket_deadline) if due is not None),
                default=None,
            )
            if deadline is not None:
                delays.append(max(1, deadline - now_ms))
        if not delays:
            app.autonomous_timer.stop()
            return
        app.autonomous_timer.start(max(min(delays), app.window.click_retry_delay_ms))

    def autonomous_timeout(self, app: PetRuntime) -> None:
        click_delay = app.window.click_retry_delay_ms
        if click_delay or app.voice.busy:
            if self.autonomous_eligible(app) or self.form_switch_eligible(app):
                app.autonomous_timer.start(click_delay or _VOICE_RETRY_MS)
            return
        now_ms = app._now_ms()
        if self.try_due_form_switch(app, now_ms) is not None:
            return
        if not self.autonomous_eligible(app):
            self.schedule_autonomous(app)
            return
        if now_ms < self.autonomous_not_before_ms:
            self.schedule_autonomous(app)
            return
        if (
            self.gaze_delays_autonomous(app)
            and now_ms - self.last_cursor_move_ms < _CURSOR_STILL_MS
        ):
            self.schedule_autonomous(app)
            return
        app.trigger_action(ActionId.RANDOM, manual=False)

    def defer_autonomous(self, app: PetRuntime) -> None:
        if (
            not app._settings.autonomous_actions_enabled
            or app._settings.wander_enabled
        ):
            return
        self.autonomous_not_before_ms = app._now_ms() + app._rng.randint(
            _AUTONOMOUS_MIN_DELAY_MS, _AUTONOMOUS_MAX_DELAY_MS
        )

    def _interaction_weights(
        self, app: PetRuntime, *, manual: bool
    ) -> tuple[tuple[ActionKey, int], ...]:
        form = app._current_form()
        # Keep only the latest structural pool for each mode. Cooldowns,
        # group history and RNG remain live on every selection.
        tuning = app._settings.pet_overrides.get(app.catalog.pet_id)
        key = (app.catalog, getattr(app, "pack_revision", None), form,
               tuple(tuning.action_weights.items()) if tuning else (),
               app.multiform.peer_rotation, app.multiform.uses_weighted_rotation,
               app._settings.auto_form_switch_enabled)
        cached = self._weights_cache.get(manual)
        if cached is not None and cached[0] == key:
            return cached[1]
        allowed = set(app.catalog.interaction_actions_for(form))
        fixed = {
            bound
            for action in app.catalog.action_ids
            for definition in (app.catalog.definition(action),)
            for bound in (definition.takeoff_action, definition.land_action)
        }
        fixed.add(app.catalog.idle_action_for(form))
        allowed.difference_update(fixed)
        defaults = dict(app.catalog.autoplay_actions())
        if form != app.catalog.default_form and not app.multiform.peer_rotation:
            for change in app.catalog.transformations:
                if change.to_form == form:
                    defaults.update(
                        (choice.action_id, choice.weight) for choice in change.resident_actions
                    )
        if not any(defaults.get(action, 0) > 0 for action in allowed):
            defaults.update((action, 1) for action in allowed)

        weights: list[tuple[ActionKey, int]] = []
        for action in app.catalog.action_ids:
            if action not in allowed:
                continue
            if not manual:
                if is_manual_only_action(app.catalog.pet_id, action):
                    continue
                transformation = app.catalog.transformation_for_enter_action(action)
                if transformation is not None and (
                    app.multiform.uses_weighted_rotation
                    or app.multiform.peer_rotation
                    or not app._settings.auto_form_switch_enabled
                ):
                    continue
            weight = app._effective_action_weight(action, defaults.get(action, 0))
            if weight > 0:
                weights.append((action, weight))
        result = tuple(weights)
        self._weights_cache[manual] = key, result
        return result

    def random_candidates(
        self, app: PetRuntime, *, manual: bool
    ) -> list[tuple[ActionKey, int]]:
        """Apply the selection filters without advancing RNG, cooldowns or group history."""
        now_ms = app._now_ms()
        weighted = [
            (action, weight)
            for action, weight in self._interaction_weights(app, manual=manual)
            if (
                self.last_action_played_ms.get(action) is None
                or now_ms - self.last_action_played_ms[action]
                >= app.catalog.definition(action).cooldown_ms
            )
        ]
        if len(weighted) > 1 and self.last_random_group is not None:
            outside_previous_group = [
                item
                for item in weighted
                if app.catalog.definition(item[0]).autoplay_group
                != self.last_random_group
            ]
            if outside_previous_group:
                weighted = outside_previous_group
        if len(weighted) > 1 and self.last_random_action is not None:
            without_repeat = [
                item for item in weighted if item[0] != self.last_random_action
            ]
            if without_repeat:
                weighted = without_repeat
        return weighted

    def choose_random_action(
        self, app: PetRuntime, *, manual: bool
    ) -> ActionKey | None:
        weighted = self.random_candidates(app, manual=manual)
        if not weighted:
            idle = app.catalog.idle_action_for(app._current_form())
            return None if app.catalog.is_speaking_action(idle) else idle
        target = app._rng.randint(1, sum(weight for _, weight in weighted))
        for action, weight in weighted:
            target -= weight
            if target <= 0:
                self.last_random_action = action
                self.last_random_group = (
                    app.catalog.definition(action).autoplay_group or None
                )
                return action
        raise RuntimeError("could not choose a random action")

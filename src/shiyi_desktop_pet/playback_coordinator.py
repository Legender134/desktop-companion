"""Coordinate access to the shared animation timeline and action completion."""

from __future__ import annotations

import math
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QPoint, Qt, Slot

from .animation_player import AnimationTimeline, PlaybackStep
from .async_preloader import AsyncAtlasPreloader
from .behavior import BehaviorEngine, BehaviorMode
from .gaze import GazeSmoother
from .geometry import Point
from .models import ActionId, ActionKey, ActionRole, AnimationSpec, PetActionDefinition, RenderedFrame
from .multiform import MultiformController, RuntimeCommand, RuntimeCommandKind
from .wander_motion import mirrored_sequence_actions, transition_action

if TYPE_CHECKING:
    from .app import DesktopPetApplication
    from .models import PetTransformationDefinition


_ANIMATION_SPEED = {"slow": 1.25, "normal": 1.0, "fast": 0.75}
_CURSOR_STILL_MS = 8_000
_AUTONOMOUS_MIN_DELAY_MS = 15_000
_AUTONOMOUS_MAX_DELAY_MS = 35_000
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


@dataclass(frozen=True, slots=True)
class _SpeakingLoop:
    action: ActionKey
    token: int
    started_ms: int


class PlaybackCoordinator(QObject):
    """Advance playback and arbitrate actions that share the same clock."""

    def __init__(self, behavior: BehaviorEngine, timeline: AnimationTimeline) -> None:
        super().__init__()
        self.behavior = behavior
        self.timeline = timeline
        self.gaze_smoother = GazeSmoother()
        self.last_tick_ms = 0
        self.fixed_look_degrees: float | None = None
        self.last_cursor_position = QPoint()
        self.last_cursor_move_ms = 0
        self.last_random_group: str | None = None
        self.last_action_played_ms: dict[ActionKey, int] = {}
        self.showcase_active = False
        self.autonomous_not_before_ms = 0
        self.showcase_queue: list[ActionKey] = []
        self.last_random_action: ActionKey | None = None
        self.live_gaze_active = False
        self._runtime_sequence_actions: deque[ActionKey] = deque()
        self._move_elapsed_ms = 0.0
        self._move_remainder_x = 0.0
        self._preview_clip = False
        self._speaking: _SpeakingLoop | None = None
        self._voice_preloader: AsyncAtlasPreloader | None = None
        self._voice_ready = False
        self._hidden_frame: tuple[ActionKey, int, str] | None = None
        self.click_transition: tuple[PetTransformationDefinition, int | None] | None = None

    @property
    def speaking_action(self) -> ActionKey | None:
        return self._speaking.action if self._speaking is not None else None

    @property
    def _visible_speech(self) -> _SpeakingLoop | None:
        return self._speaking if self._voice_ready else None

    def is_idle_for_speaking(self, app: DesktopPetApplication) -> bool:
        """Dedicated speaking actions only take visual ownership while standing idle."""
        return (
            app._pending_playback is None
            and self._timeline_owner(app) in {PlaybackOwner.BASE, PlaybackOwner.FIXED_LOOK}
        )

    def start_speaking(self, app: DesktopPetApplication, action: ActionKey, token: int) -> bool:
        catalog = app.catalog
        if action not in catalog.action_ids or not self.is_idle_for_speaking(app):
            return False
        quality = app._effects_quality()
        loop = _SpeakingLoop(action, token, app._now_ms())
        self._speaking = loop
        self._hidden_frame = None
        self._voice_ready = not catalog.needs_async_preload(action, quality)
        if self._voice_ready:
            self._render_speaking(app, loop, loop.started_ms)
        else:
            # A talking row must not cancel the regular owner's pending decode or its SFX.
            if self._voice_preloader is None:
                self._voice_preloader = AsyncAtlasPreloader(app.window)
                self._voice_preloader.preloadFinished.connect(
                    self._speaking_preloaded, Qt.ConnectionType.QueuedConnection
                )
            self._voice_preloader.request(lambda: catalog.preload_action_atlases(action, quality), (app, loop))
        app._sync_animation_timer_pacing()
        return True

    @Slot(int, object, object)
    def _speaking_preloaded(self, generation: int, payload: object, error: object) -> None:
        app, loop = payload
        if self._speaking is not loop or generation != self._voice_preloader.generation:
            return
        if error is None and self.is_idle_for_speaking(app):
            self._voice_ready = True
            with app._recover_atlas_errors():
                self._render_speaking(app, loop, app._now_ms())
                app._sync_animation_timer_pacing()
        else:
            self._speaking = None
            self._voice_ready = False

    def stop_speaking(self, app: DesktopPetApplication, token: int) -> None:
        if self._speaking is None or self._speaking.token != token:
            return
        self._speaking = None
        self._hidden_frame = None
        self._voice_ready = False
        if self._voice_preloader is not None:
            self._voice_preloader.cancel()
        # Let the original timeline render again, including after a staged window swap.
        if app.animation_timer.isActive() and not app._shut_down:
            app._sync_animation_timer_pacing()
            app._render_current_frame()

    def shutdown_speaking(self) -> None:
        if self._voice_preloader is not None:
            self._voice_preloader.shutdown()

    @staticmethod
    def _render_speaking(app: DesktopPetApplication, loop: _SpeakingLoop, now_ms: int) -> None:
        mouth_active, active_speech_ms = app.voice.speech_visual_state(loop.token, now_ms)
        if mouth_active:
            index = app.catalog.spec(loop.action).frame_index_at(active_speech_ms)
        else:
            index = 0
        app._show_frame(app.catalog.rendered_frame(loop.action, index, app._effects_quality()))

    def _preload_hidden_frame(self, app: DesktopPetApplication, action: ActionKey, index: int) -> None:
        # The underlying timeline keeps advancing while speech owns the window.
        quality = app._effects_quality()
        key = (action, index, quality)
        if key != self._hidden_frame:
            self._hidden_frame = key
            app._queue_action_rows(action, index - 1, quality)

    def start(self, action: ActionKey, now_ms: int) -> None:
        self.timeline.start(action, now_ms)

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
        self, app: DesktopPetApplication, command: RuntimeCommand, *, finished_action: ActionKey | None = None,
    ) -> None:
        transition, voice_token = self.click_transition or (None, None)
        self.click_transition = None
        if transition and finished_action == transition.enter_action and app._current_form() == transition.to_form:
            app._sync_voice_form(click_voice_token=voice_token)
        else:
            app._sync_voice_form(autoplay=True)
        self._reset_runtime_movement(app)
        if command.kind in {RuntimeCommandKind.CLEANUP, RuntimeCommandKind.FINISH} or command.action is None:
            if app._pending_playback is not None:
                app._cancel_playback_preload(resume_pacing=False)
            app._record_runtime_started(command)
            app._finish_scripted_playback()
            if command.kind is RuntimeCommandKind.CLEANUP:
                self.start(app.catalog.idle_action_for(app._current_form()), app._now_ms())
                app._schedule_wander()
                self.schedule_autonomous(app)
                app._show_cleanup_frame()
                app._sync_animation_timer_pacing()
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
        app.autonomous_timer.stop()
        self.fixed_look_degrees = None
        app._interrupt_wander(reschedule=False)
        app._runtime_repeat_remaining = command.repeat_count
        app._runtime_step_hold_ms = command.hold_ms
        app._runtime_hold_until_ms = None
        performed = (
            self._runtime_sequence_actions.popleft() if self._runtime_sequence_actions else action
        )
        self._start_runtime_action(app, action, performed, command=command)

    def _start_runtime_action(
        self, app: DesktopPetApplication, authored: ActionKey, action: ActionKey,
        *, command: RuntimeCommand | None = None,
    ) -> None:
        definition = app.catalog.definition(action)
        overlay = app.multiform.transition_overlay
        if overlay is None and definition.role is ActionRole.BURST_MOVE:
            action = app._motion.resolve_manual_burst_action(app, definition)
            definition = app.catalog.definition(action)
        self._move_elapsed_ms = 0.0
        app.voice.retire_visual()
        self.behavior.begin_scripted(action)

        def start() -> None:
            if overlay is not None and self._visible_speech is None:
                app._show_frame(self._runtime_frame(app, action, 0))
                app.window.repaint()
                if app.catalog.form_transition_effect.swap_frame > 0:
                    idle = app.catalog.idle_action_for(overlay[1])
                    app.catalog.rendered_frame(idle, 0, app._effects_quality())
            elif definition.role is ActionRole.BURST_MOVE:
                self._prepare_burst_frame(app, definition)
            now_ms = app._now_ms()
            if command is not None:
                app._record_runtime_started(command)
            self.timeline.start(authored, now_ms, performed_action=action)
            if overlay is None and definition.role is not ActionRole.BURST_MOVE and self._visible_speech is None:
                app._show_frame(self._runtime_frame(app, action, 0))
            self.last_action_played_ms[action] = now_ms
            if app._started:
                app.music.ensure_playing_for_action(action)
            app._sync_animation_timer_pacing()

        app._start_when_ready(action, PlaybackOwner.SCRIPTED, start, overlay=overlay)

    def _prepare_burst_frame(self, app: DesktopPetApplication, definition: PetActionDefinition) -> None:
        if self._visible_speech is None:
            app._show_frame(app.catalog.rendered_frame(definition.action_id, 0, app._effects_quality()))
        app._motion.prepare_manual_burst(app, definition)

    def _reset_runtime_movement(self, app: DesktopPetApplication) -> None:
        self._move_elapsed_ms = 0.0
        self._move_remainder_x = 0.0
        app._motion.finish_manual_burst(
            app, snap=self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
        )

    def clear_runtime_motion(self, app: DesktopPetApplication) -> None:
        self.click_transition = None
        self._runtime_sequence_actions.clear()
        self._reset_runtime_movement(app)
        self.behavior.scripted_finished()
        if app._pending_playback is PlaybackOwner.SCRIPTED:
            app._cancel_playback_preload()

    def play_action(self, app: DesktopPetApplication, action: ActionKey, *, defer_autonomous: bool,
                    preview: bool = False, interaction_voice: bool = True) -> None:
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

        def start() -> None:
            if definition.role is ActionRole.BURST_MOVE:
                self._prepare_burst_frame(app, definition)
            now_ms = app._now_ms()
            self.start(action, now_ms)
            if definition.role is not ActionRole.BURST_MOVE and self._visible_speech is None:
                app._show_frame(app.catalog.rendered_frame(action, 0, app._effects_quality()))
            self.last_action_played_ms[action] = now_ms
            if app._started:
                app.music.ensure_playing_for_action(action)
            if (
                interaction_voice and app._started and app.catalog.has_voice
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
            app._sync_animation_timer_pacing()

        app._start_when_ready(action, PlaybackOwner.MANUAL, start)

    def start_showcase(self, app: DesktopPetApplication) -> None:
        app._hard_cancel_runtime()
        self.cancel_showcase()
        self.showcase_active = True
        self.showcase_queue = list(app.catalog.showcase_actions())
        self.defer_autonomous(app)
        self.play_next_showcase_action(app)

    def play_next_showcase_action(self, app: DesktopPetApplication) -> None:
        if self.showcase_queue:
            action = self.showcase_queue.pop(0)
            self.play_action(app, action, defer_autonomous=False)
            return
        self.showcase_active = False
        self.behavior.manual_finished()
        self.resume_base(app)

    def cancel_showcase(self) -> None:
        self.showcase_active = False
        self.showcase_queue.clear()

    def tick(self, app: DesktopPetApplication, now_ms: int | None = None) -> None:
        now_ms = app._now_ms() if now_ms is None else now_ms
        delta_seconds = min(0.1, max(0.0, (now_ms - self.last_tick_ms) / 1000.0))
        self.last_tick_ms = now_ms
        if app._pending_playback is not None:
            if loop := self._visible_speech:
                self._render_speaking(app, loop, now_ms)
            return
        owner = self._timeline_owner(app)
        if owner is PlaybackOwner.SUSPENDED:
            app._refresh_hover_snapshot()
            return
        # Keep movement, scripted boundaries and action SFX on their original clock.
        # Only the visible frame belongs to the utterance.
        if owner in {PlaybackOwner.SCRIPTED, PlaybackOwner.MANUAL}:
            self.advance_manual(app, now_ms)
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

    def _timeline_owner(self, app: DesktopPetApplication) -> PlaybackOwner:
        return self.frame_owner(
            self.behavior.mode,
            fixed_look=self.fixed_look_degrees is not None and app.catalog.supports_gaze_for(app._current_form()),
            wander_target=app.wander_target is not None,
        )

    def next_frame_delay_ms(self, app: DesktopPetApplication, now_ms: int) -> int:
        """Wake at the next visible frame or underlying motion/animation boundary."""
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
            return max(4, min(voice_delay, self._timeline_delay_ms(app, owner, now_ms)))
        return self._timeline_delay_ms(app, owner, now_ms)

    def _timeline_delay_ms(self, app: DesktopPetApplication, owner: PlaybackOwner, now_ms: int) -> int:
        if owner in {PlaybackOwner.SUSPENDED, PlaybackOwner.FIXED_LOOK}:
            return 250
        if owner is PlaybackOwner.WANDER:
            return 16
        action: ActionKey | None = None
        spec: AnimationSpec | None = None
        if owner is PlaybackOwner.BASE:
            if self.live_gaze_active:
                return 16
            action = app.catalog.idle_action_for(app._current_form())
            spec = app.catalog.spec(action)
        elif owner is PlaybackOwner.MANUAL:
            action = self.behavior.current_action
            if action is None:
                return 16
            definition = app.catalog.definition(action)
            if definition.role in {ActionRole.MOVE, ActionRole.BURST_MOVE}:
                return 16
            spec = app.catalog.spec(action)
        elif owner is PlaybackOwner.SCRIPTED:
            action = self.behavior.current_action
            if action is None or app._runtime_hold_until_ms is not None:
                return 16
            definition = app.catalog.definition(action)
            if (
                app.multiform.transition_overlay is None
                and definition.role in {ActionRole.MOVE, ActionRole.BURST_MOVE}
            ):
                return 16
            spec = _scripted_spec(app.catalog.spec(self.timeline.action), app.multiform)
        if spec is None:
            return 16
        adjusted_now = self.adjusted_time(app, now_ms)
        elapsed = max(0, adjusted_now - self.timeline.started_ms)
        rem_source = spec.ms_until_next_frame(elapsed)
        delay = round(rem_source * self.speed_multiplier(app))
        return max(1, delay)

    def _can_wander(self, app: DesktopPetApplication) -> bool:
        return (
            self.behavior.mode is BehaviorMode.WANDER
            and self.fixed_look_degrees is None
            and (app.wander_target is not None or app._motion.can_wander(app))
            and not app._shut_down
        )

    def begin_wander(self, app: DesktopPetApplication) -> None:
        motion = app._motion
        if not self._can_wander(app) or motion.target is not None:
            return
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
        if app.voice.busy and (
            app._action_has_dedicated_audio(takeoff)
            or app._action_has_dedicated_audio(action)
        ):
            motion.reset()
            app._wander_waiting_for_voice = True
            return
        app.voice.retire_visual()
        phase = "takeoff" if takeoff is not None else "travel"
        self._start_wander_clip(app, takeoff or action, phase)

    def _start_wander_clip(
        self,
        app: DesktopPetApplication,
        action: ActionKey,
        phase: str,
    ) -> None:
        if not self._can_wander(app) or app.wander_target is None:
            return

        def start() -> None:
            initial = app._motion.phase is None
            app._motion.phase = phase
            self._show_wander_frame(app, action, 0)
            started_ms = app._now_ms()
            self.start(action, started_ms)
            if initial and app._motion.action is not None:
                self.last_action_played_ms[app._motion.action] = started_ms
            app._sync_animation_timer_pacing()

        app._start_when_ready(action, PlaybackOwner.WANDER, start)

    def _show_wander_frame(self, app: DesktopPetApplication, action: ActionKey, index: int) -> None:
        if self._visible_speech is None:
            app._show_frame(app.catalog.rendered_frame(action, index, app._effects_quality()))
        else:
            self._preload_hidden_frame(app, action, index)

    def _show_wander_idle(self, app: DesktopPetApplication, now_ms: int) -> None:
        idle = app.catalog.idle_action_for(app._current_form())
        self.start(idle, now_ms)
        self._show_wander_frame(app, idle, 0)

    def advance_wander(self, app: DesktopPetApplication, now_ms: int, delta_seconds: float) -> None:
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
            step = self.timeline.advance(adjusted_now, app.catalog.spec(transition))
            self._show_wander_frame(app, transition, step.frame_index)
            if step.finished and motion.phase == "takeoff":
                self._start_wander_clip(app, action, "travel")
            elif step.finished:
                self.finish_wander(app, now_ms, target)
            return

        definition = app.catalog.definition(action)
        spec = app.catalog.spec(action)
        elapsed_ms = max(0, adjusted_now - self.timeline.started_ms)
        burst_step = (
            self.timeline.advance(adjusted_now, spec) if definition.role is ActionRole.BURST_MOVE else None
        )
        index = burst_step.frame_index if burst_step is not None else spec.frame_index_at(elapsed_ms)
        self._show_wander_frame(app, action, index)
        current = motion.position or app._pet_position()
        position = motion.travel_position(
            app, current, target, area, definition, elapsed_ms, delta_seconds
        )
        motion.position = position
        app._move_window(position)
        arrived = (
            burst_step.finished
            if burst_step is not None
            else position == target
        )
        if not arrived:
            return
        land = transition_action(app.catalog, action, "land")
        if land is not None:
            motion.target = position
            self._start_wander_clip(app, land, "land")
        else:
            self.finish_wander(app, now_ms, target)

    def finish_wander(self, app: DesktopPetApplication, now_ms: int, target: Point) -> None:
        if not self._can_wander(app) or app.wander_target != target:
            return
        app._move_window(target)
        app._motion.reset()
        self.start(app.catalog.idle_action_for(app._current_form()), now_ms)
        offer = self.try_due_form_switch(app, now_ms)
        if offer is not None:
            if not offer:
                self.schedule_wander(app)
            return
        if app._rng.random() < 0.35:
            app.trigger_action(ActionId.RANDOM, manual=False)
        else:
            self.schedule_wander(app)
            self.schedule_autonomous(app)

    def schedule_wander(self, app: DesktopPetApplication) -> None:
        if app._settings.wander_enabled and self._can_wander(app) and app.wander_target is None:
            minimum, maximum, _ = _WANDER_PROFILES.get(
                app._settings.wander_intensity, _WANDER_PROFILES["standard"]
            )
            app.wander_timer.start(app._rng.randint(minimum, maximum))

    def interrupt_wander(self, app: DesktopPetApplication, *, reschedule: bool) -> bool:
        motion = app._motion
        was_active = motion.target is not None or motion.direction != 0
        app.wander_timer.stop()
        motion.reset()
        if was_active and self._can_wander(app):
            self._show_wander_idle(app, app._now_ms())
        if app._pending_playback is PlaybackOwner.WANDER:
            app._cancel_playback_preload()
        if reschedule:
            self.schedule_wander(app)
            self.schedule_autonomous(app)
        return was_active

    def advance_manual(self, app: DesktopPetApplication, now_ms: int) -> None:
        if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE:
            self.advance_runtime(app, now_ms)
            return
        action = self.behavior.current_action
        if action is None:
            self.resume_base(app)
            return
        spec = app.catalog.spec(action)
        definition = app.catalog.definition(action)
        playback_spec = (
            replace(spec, loops=1)
            if (self._preview_clip or definition.role is ActionRole.MOVE) and spec.loops is None
            else spec
        )
        adjusted_now = self.adjusted_time(app, now_ms)
        step = self.timeline.advance(adjusted_now, playback_spec)
        if self._visible_speech is None:
            effect = app.catalog.form_transition_effect
            if self._preview_clip and effect is not None and action == effect.action:
                form = app._current_form()
                frame = app.catalog.transition_frame(form, form, step.frame_index, app._effects_quality())
            else:
                frame = app.catalog.rendered_frame(action, step.frame_index, app._effects_quality())
            app._show_frame(frame)
        else:
            self._preload_hidden_frame(app, action, step.frame_index)
        if definition.role is ActionRole.BURST_MOVE:
            elapsed_ms = max(0, adjusted_now - self.timeline.started_ms)
            app._motion.advance_manual_burst(app, elapsed_ms, definition)
        elif definition.role is ActionRole.MOVE:
            self._advance_move(app, definition.direction, playback_spec, now_ms, step.finished)
        if step.finished:
            app._motion.finish_manual_burst(app, snap=True)
            if self.showcase_active:
                self.play_next_showcase_action(app)
                return
            self.behavior.manual_finished()
            self.resume_base(app)

    def advance_runtime(self, app: DesktopPetApplication, now_ms: int) -> None:
        controller = app.multiform
        action = self.behavior.current_action
        if action is None:
            app._hard_cancel_runtime()
            self.resume_base(app)
            return
        if app._runtime_hold_until_ms is not None:
            if self._visible_speech is None:
                last_index = app.catalog.spec(action).frame_count - 1
                app._show_frame(self._runtime_frame(app, action, last_index))
            if now_ms < app._runtime_hold_until_ms:
                return
            app._runtime_hold_until_ms = None
            self.finish_runtime_clip(app, now_ms)
            return

        spec = _scripted_spec(app.catalog.spec(self.timeline.action), controller)
        step, elapsed_ms = self._runtime_step(app, action, now_ms, spec)
        if self._visible_speech is None:
            app._show_frame(self._runtime_frame(app, action, step.frame_index))
        else:
            hidden = app.catalog.form_transition_effect.action if controller.transition_overlay is not None else action
            self._preload_hidden_frame(app, hidden, step.frame_index)
        definition = app.catalog.definition(action)
        overlay = controller.transition_overlay is not None
        if not overlay and definition.role is ActionRole.BURST_MOVE:
            app._motion.advance_manual_burst(app, elapsed_ms, definition)
        elif not overlay and definition.role is ActionRole.MOVE and definition.direction:
            self._advance_move(app, definition.direction, spec, now_ms, step.finished)
        if not step.finished:
            return
        app._motion.finish_manual_burst(app, snap=True)
        if app._runtime_repeat_remaining > 1:
            app._runtime_repeat_remaining -= 1
            self._start_runtime_action(app, self.timeline.action, action)
            return
        if app._runtime_step_hold_ms > 0:
            app._runtime_hold_until_ms = now_ms + round(
                app._runtime_step_hold_ms * self.speed_multiplier(app)
            )
            return
        self.finish_runtime_clip(app, now_ms)

    def _advance_move(
        self, app: DesktopPetApplication, direction: int, spec: AnimationSpec, now_ms: int,
        finished: bool,
    ) -> None:
        elapsed = max(0, now_ms - self.timeline.started_ms)
        if spec.loops is not None:
            end = spec.cycle_ms * spec.loops * self.speed_multiplier(app)
            elapsed = end if finished else min(end, elapsed)
        delta_ms = elapsed - self._move_elapsed_ms
        if delta_ms > 0:
            self._move_elapsed_ms = elapsed
            self._move_remainder_x = app._motion.advance_horizontal_move(
                app, direction, delta_ms / 1000.0, self._move_remainder_x
            )

    def _runtime_step(
        self, app: DesktopPetApplication, action: ActionKey, now_ms: int, spec: AnimationSpec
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

    def finish_runtime_clip(self, app: DesktopPetApplication, now_ms: int) -> None:
        speed = self.speed_multiplier(app)

        def duration(action: ActionKey) -> int:
            return math.ceil(_configured_action_duration_ms(app.catalog.spec(action)) * speed)

        app.multiform.set_automatic_switch_mode(app._settings.form_switch_mode)
        command = app.multiform.action_finished(now_ms, duration)
        self.execute_runtime_command(app, command, finished_action=self.timeline.action)

    def speed_multiplier(self, app: DesktopPetApplication) -> float:
        return _ANIMATION_SPEED.get(app._settings.animation_speed, 1.0)

    def adjusted_time(self, app: DesktopPetApplication, now_ms: int) -> int:
        elapsed = max(0, now_ms - self.timeline.started_ms)
        return self.timeline.started_ms + round(
            elapsed / self.speed_multiplier(app)
        )

    def request_fixed_look(self, app: DesktopPetApplication, degrees: float) -> None:
        current_form = app._current_form()
        manual_burst = (
            self.behavior.mode is BehaviorMode.MANUAL_ACTION
            and app.catalog.definition(self.behavior.current_action).role is ActionRole.BURST_MOVE
        )
        if self.showcase_active or manual_burst:
            if app._pending_playback is PlaybackOwner.MANUAL:
                app._cancel_playback_preload()
            self.cancel_showcase()
            app._motion.finish_manual_burst(app, snap=False)
            self.behavior.manual_finished()
            self.start(app.catalog.idle_action_for(current_form), app._now_ms())
        app._interrupt_wander(reschedule=False)
        self.fixed_look_degrees = degrees
        self.behavior.request_gaze(degrees)
        app._sync_animation_timer_pacing()
        if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE or self._visible_speech is not None:
            return
        if app.catalog.supports_gaze_for(current_form):
            app._show_frame(app._nearest_rendered_look_frame(degrees))
        else:
            self.render_base(app, app._now_ms())

    def gaze_tick(
        self,
        app: DesktopPetApplication,
        cursor: QPoint,
        cursor_angle: Callable[..., float | None],
    ) -> None:
        now_ms = app._now_ms()
        app._refresh_hover_snapshot(cursor)
        cursor_moved = cursor != self.last_cursor_position
        if cursor_moved:
            self.last_cursor_position = QPoint(cursor)
            self.last_cursor_move_ms = now_ms
            if self.gaze_delays_autonomous(app):
                self.schedule_autonomous(app)
        if self.fixed_look_degrees is not None:
            return
        if (
            not app.catalog.supports_gaze_for(app._current_form())
            or not app._settings.gaze_enabled
        ):
            self.live_gaze_active = False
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
                self.gaze_smoother.reset()
                self.behavior.request_gaze(None)
                if owns_playback:
                    self.start(
                        app.catalog.idle_action_for(app._current_form()), now_ms
                    )
                    self.render_current_frame(app)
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
            dead_zone=24 * app._settings.scale_percent / 100.0,
        )
        smoothed = self.gaze_smoother.update(direction, now_ms)
        self.behavior.request_gaze(0.0 if smoothed is None else smoothed)
        if activating_gaze:
            app._sync_animation_timer_pacing()

    def render_base(self, app: DesktopPetApplication, now_ms: int) -> None:
        if self._visible_speech is not None:
            return
        if self.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE and self.behavior.current_action is not None:
            self._render_runtime_frame(app, self.behavior.current_action, now_ms)
            return
        current_form = app._current_form()
        supports_gaze = app.catalog.supports_gaze_for(current_form)
        if self.fixed_look_degrees is not None and supports_gaze:
            app._show_frame(
                app._nearest_rendered_look_frame(self.fixed_look_degrees)
            )
            return
        if (
            supports_gaze
            and self.behavior.mode is BehaviorMode.GAZE
            and self.behavior.gaze_degrees is not None
        ):
            app._show_frame(app._nearest_rendered_look_frame(self.behavior.gaze_degrees))
            return
        idle = app.catalog.idle_action_for(current_form)
        spec = app.catalog.spec(idle)
        if spec.loops is not None:
            spec = replace(spec, loops=None)
        step = self.timeline.advance(self.adjusted_time(app, now_ms), spec)
        if self.timeline.action != idle:
            self.start(idle, now_ms)
            step = self.timeline.advance(now_ms, spec)
        app._show_frame(
            app.catalog.rendered_frame(idle, step.frame_index, app._effects_quality())
        )

    def _render_runtime_frame(
        self, app: DesktopPetApplication, action: ActionKey, now_ms: int
    ) -> None:
        if app._runtime_hold_until_ms is not None:
            index = app.catalog.spec(action).frame_count - 1
        else:
            spec = _scripted_spec(app.catalog.spec(self.timeline.action), app.multiform)
            step, _ = self._runtime_step(app, action, now_ms, spec)
            index = step.frame_index
        app._show_frame(self._runtime_frame(app, action, index))

    @staticmethod
    def _runtime_frame(app: DesktopPetApplication, action: ActionKey, index: int) -> RenderedFrame:
        quality = app._effects_quality()
        overlay = app.multiform.transition_overlay
        if overlay is not None:
            return app.catalog.transition_frame(*overlay, index, quality)
        return app.catalog.rendered_frame(action, index, quality)

    def render_current_frame(self, app: DesktopPetApplication) -> None:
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
            app._show_frame(
                app.catalog.rendered_frame(action, step.frame_index, app._effects_quality())
            )
        else:
            self.render_base(app, now_ms)

    def resume_base(self, app: DesktopPetApplication) -> None:
        now = app._now_ms()
        self.start(app.catalog.idle_action_for(app._current_form()), now)
        self.render_base(app, now)
        if self.behavior.mode is BehaviorMode.WANDER:
            app._schedule_wander()
        self.schedule_autonomous(app)
        app._sync_animation_timer_pacing()

    def autonomous_eligible(self, app: DesktopPetApplication) -> bool:
        return (
            app._settings.autonomous_actions_enabled
            and not app._settings.wander_enabled
            and bool(self._interaction_weights(app, manual=False))
            and not (
                app._settings.gaze_enabled
                and app._settings.gaze_mode == "always"
                and app.catalog.supports_gaze_for(app._current_form())
            )
            and self.behavior.mode in {BehaviorMode.IDLE, BehaviorMode.GAZE}
            and self.behavior.current_action is None
            and self.fixed_look_degrees is None
            and not self.showcase_active
            and not app._shut_down
        )

    def gaze_delays_autonomous(self, app: DesktopPetApplication) -> bool:
        return (
            app._settings.gaze_enabled
            and app._settings.gaze_mode == "active"
            and app.catalog.supports_gaze_for(app._current_form())
        )

    def form_switch_eligible(self, app: DesktopPetApplication) -> bool:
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

    def try_due_form_switch(self, app: DesktopPetApplication, now_ms: int) -> bool | None:
        """Return whether an offer started, or None when nothing was offered."""
        if not self.form_switch_eligible(app):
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
                command = controller.request_restore()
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
            if candidate.kind == "transformation":
                started = app.trigger_transformation(candidate.key, manual=False)
            else:
                started = app.trigger_sequence(candidate.key, manual=False)
            if started:
                self.schedule_autonomous(app)
            else:
                # Leave the unconsumed deadline in place but avoid polling every millisecond.
                app.autonomous_timer.start(scheduler.DEFER_DELAY_MS)
            return started
        if bucket_deadline is not None and bucket_deadline <= now_ms:
            scheduler.defer(now_ms)
        return None

    def schedule_autonomous(self, app: DesktopPetApplication) -> None:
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
        if form_ok:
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
        app.autonomous_timer.start(min(delays))

    def autonomous_timeout(self, app: DesktopPetApplication) -> None:
        if app.voice.busy:
            app._autonomous_waiting_for_voice = True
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

    def defer_autonomous(self, app: DesktopPetApplication) -> None:
        if (
            not app._settings.autonomous_actions_enabled
            or app._settings.wander_enabled
        ):
            return
        self.autonomous_not_before_ms = app._now_ms() + app._rng.randint(
            _AUTONOMOUS_MIN_DELAY_MS, _AUTONOMOUS_MAX_DELAY_MS
        )

    def _interaction_weights(
        self, app: DesktopPetApplication, *, manual: bool
    ) -> list[tuple[ActionKey, int]]:
        form = app._current_form()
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
        return weights

    def choose_random_action(
        self, app: DesktopPetApplication, *, manual: bool
    ) -> ActionKey | None:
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

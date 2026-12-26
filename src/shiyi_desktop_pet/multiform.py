"""Pure state transitions for pet forms, transformations, and sequences."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
import random

from .models import (
    ActionKey,
    PetFormDefinition,
    PetFormTransitionEffect,
    PetSequenceDefinition,
    PetSequenceStep,
    PetTransformationDefinition,
)


_PEER_MIN_MS_PER_INTERACTION = 15_000
_PEER_MAX_MS_PER_INTERACTION = 30_000
_MAX_RESIDENCE_MS = 1_200_000


class RuntimeCommandKind(StrEnum):
    PLAY = "play"
    SET_FORM = "setForm"
    CLEANUP = "cleanup"
    FINISH = "finish"


@dataclass(frozen=True)
class RuntimeCommand:
    kind: RuntimeCommandKind
    action: ActionKey | None = None
    form: str | None = None
    repeat_count: int = 1
    hold_ms: int = 0
    started_kind: str | None = None
    started_key: str | None = None
    started_manual: bool | None = None
    music_resume_token: int | None = None


class _Operation(StrEnum):
    IDLE = "idle"
    REPRESENTATIVE = "representative"
    ENTER = "enter"
    RESIDENT = "resident"
    EXIT = "exit"
    FORM_SWITCH = "formSwitch"
    SEQUENCE = "sequence"


class _RequestKind(StrEnum):
    FORM = "form"
    TRANSFORMATION = "transformation"
    SEQUENCE = "sequence"


@dataclass(frozen=True)
class _PendingRequest:
    kind: _RequestKind
    key: str
    manual: bool
    hold_form: bool = False
    action: ActionKey | None = None
    switch_mode: str | None = None
    music_resume_token: int | None = None


@dataclass(frozen=True)
class _FormSwitch:
    target: str
    action_after: ActionKey | None
    overlay: bool
    music_resume_token: int | None = None


class MultiformController:
    """Advance pet definitions one completed action at a time."""

    def __init__(
        self,
        *,
        default_form: str,
        forms: tuple[PetFormDefinition, ...],
        transformations: tuple[PetTransformationDefinition, ...],
        sequences: tuple[PetSequenceDefinition, ...],
        rng: random.Random,
        speaking_actions: frozenset[ActionKey] = frozenset(),
        form_transition_effect: PetFormTransitionEffect | None = None,
        form_rotation_mode: str = "hubDefault",
        now_ms: int = 0,
        hold_form: bool = False,
    ) -> None:
        self._default_form = default_form
        self._current_form = default_form
        self._form_map = {form.key: form for form in forms}
        self._transformation_map = {
            transformation.key: transformation
            for transformation in transformations
        }
        self._transformation_by_form = {
            transformation.to_form: transformation
            for transformation in transformations
            if transformation.from_form == default_form
        }
        self._transformations_by_pair = {
            (transformation.from_form, transformation.to_form): transformation
            for transformation in transformations
        }
        self._form_transition_effect = form_transition_effect
        self.peer_rotation = form_rotation_mode == "peerUniform"
        self.direct_form_switches = (
            self.peer_rotation
            or form_transition_effect is not None
            or any(transformation.from_form != default_form for transformation in transformations)
        )
        missing_exits = (
            set(self._form_map)
            - {self._default_form}
            - set(self._transformation_by_form)
        )
        if missing_exits and not self.direct_form_switches:
            raise ValueError(
                "non-default forms must have a transformation exit: "
                + ", ".join(sorted(missing_exits))
            )
        self._sequence_map = {sequence.key: sequence for sequence in sequences}
        self._rng = rng
        self._speaking_actions = speaking_actions
        self._form_weights: dict[str, int] = {}
        self._action_weights: dict[ActionKey, int] = {}
        self._automatic_switch_mode = "transition"

        self._operation = _Operation.IDLE
        self._transformation: PetTransformationDefinition | None = None
        self._resident_deadline_ms: int | None = None
        self._resident_started_ms: int | None = None
        self._last_resident: ActionKey | None = None
        self._sequence_steps: deque[PetSequenceStep] = deque()
        self._pending: _PendingRequest | None = None
        self._manual_transition = False
        self._stop_requested = False
        self._restore_requested = False
        self._hold_form = hold_form
        self._held_since_ms: int | None = None
        self._selected_entry: _PendingRequest | None = None
        self._selected_residence_ms: int | None = None
        self._idle_exit_deadline_ms: int | None = None
        self._form_switch: _FormSwitch | None = None
        if self.peer_rotation:
            self._start_peer_residence(now_ms)

    def set_hold_form(self, hold: bool, now_ms: int = 0) -> None:
        if (self.peer_rotation or self.uses_weighted_rotation) and hold != self._hold_form:
            if hold:
                self._held_since_ms = now_ms
            else:
                if self._held_since_ms is not None and self._idle_exit_deadline_ms is not None:
                    self._idle_exit_deadline_ms += max(0, now_ms - self._held_since_ms)
                self._held_since_ms = None
        self._hold_form = bool(hold)
        pending = self._pending
        if pending is not None and pending.kind is not _RequestKind.SEQUENCE:
            self._pending = replace(pending, hold_form=self._hold_form)

    @property
    def uses_weighted_rotation(self) -> bool:
        return bool(self._form_weights)

    def set_tuning(
        self,
        form_weights: Mapping[str, int],
        action_weights: Mapping[ActionKey, int],
        now_ms: int,
    ) -> None:
        """Apply current settings without interrupting authored clips."""
        new_weights = {
            form: form_weights[form] for form in self._form_map
            if form_weights.get(form, 0) > 0
        }
        self._action_weights = dict(action_weights)
        was_weighted = self.uses_weighted_rotation
        self._form_weights = new_weights
        if was_weighted == self.uses_weighted_rotation or self.peer_rotation:
            return
        if self.uses_weighted_rotation:
            if not self.busy:
                self._ensure_idle_deadline(now_ms)
        elif self._current_form == self._default_form:
            self._idle_exit_deadline_ms = None

    def set_automatic_switch_mode(self, switch_mode: str) -> None:
        self._automatic_switch_mode = switch_mode

    def automatic_form_allowed(self, form: str) -> bool:
        return not self._form_weights or form in self._form_weights

    def _choose_rotation_form(self) -> str:
        return self._rng.choices(
            tuple(self._form_weights), weights=tuple(self._form_weights.values()), k=1
        )[0]

    @property
    def current_form(self) -> str:
        return self._current_form

    @property
    def current_transformation(self) -> PetTransformationDefinition | None:
        if self.peer_rotation:
            return self._transformation
        return self._transformation or self._transformation_by_form.get(self._current_form)

    @property
    def exit_requested(self) -> bool:
        return (
            self._stop_requested
            or self._operation is _Operation.EXIT
            or self._transition_at_sequence_boundary
            or (
                self._hold_form
                and self._pending is not None
                and self._transformation is not None
                and self._transformation.ramp_duration_ms is not None
            )
        )

    @property
    def engaged(self) -> bool:
        return self._operation is not _Operation.IDLE or self._current_form != self._default_form

    @property
    def busy(self) -> bool:
        return self._operation not in {_Operation.IDLE, _Operation.REPRESENTATIVE}

    @property
    def playing_resident(self) -> bool:
        return self._operation is _Operation.RESIDENT

    @property
    def natural_form_boundary(self) -> bool:
        """Completing this clip can advance forms without another user command."""
        if self._stop_requested or (self._pending is not None and self._pending.manual):
            return False
        if self._operation in {_Operation.ENTER, _Operation.EXIT, _Operation.FORM_SWITCH}:
            return not self._manual_transition
        return self.playing_resident and not self._hold_form

    @property
    def playing_sequence(self) -> bool:
        return self._operation is _Operation.SEQUENCE

    def sequence(self, key: str) -> PetSequenceDefinition:
        return self._sequence_map[key]

    @property
    def playing_form_switch(self) -> bool:
        return self._operation is _Operation.FORM_SWITCH

    @property
    def transition_overlay(self) -> tuple[str, str] | None:
        switch = self._form_switch
        if switch is not None and switch.overlay:
            return self._current_form, switch.target
        return None

    @property
    def _transition_at_sequence_boundary(self) -> bool:
        return (
            self.playing_sequence
            and self._pending is not None
            and self._pending.switch_mode == "transition"
        )

    @property
    def has_queued_choreography(self) -> bool:
        return self._pending is not None and self._pending.switch_mode is None

    @property
    def idle_exit_deadline_ms(self) -> int | None:
        """When the idle active form can next leave residence."""
        if self._operation is _Operation.IDLE and not self._hold_form:
            return self._idle_exit_deadline_ms
        return None

    @property
    def complete_loop_once(self) -> bool:
        """Bound looping sequence steps and same-form representatives."""
        return self._operation in {_Operation.SEQUENCE, _Operation.REPRESENTATIVE}

    def request_due_peer_switch(self, now_ms: int) -> RuntimeCommand | None:
        deadline = self.idle_exit_deadline_ms
        if not self.peer_rotation or deadline is None or now_ms < deadline:
            return None
        peers = tuple(form for form in self._form_map if form != self._current_form)
        if self.uses_weighted_rotation:
            target = self._choose_rotation_form()
            if target == self._current_form:
                self._start_peer_residence(now_ms)
                return None
        else:
            target = self._rng.choice(peers)
        return self._request_transition(
            _PendingRequest(_RequestKind.FORM, target, False), now_ms
        )

    def request_due_weighted_switch(
        self, now_ms: int
    ) -> RuntimeCommand | None:
        deadline = self.idle_exit_deadline_ms
        if not self.uses_weighted_rotation or deadline is None or now_ms < deadline:
            return None
        target = self._choose_rotation_form()
        if target == self._current_form:
            self._start_peer_residence(now_ms)
            return None
        if self._automatic_switch_mode == "instant":
            return self._select_form(target, now_ms, hold_form=False, action=None)
        if self.direct_form_switches:
            return self._request_transition(
                _PendingRequest(_RequestKind.FORM, target, False), now_ms
            )
        if self._current_form == self._default_form:
            return self.request_transformation(
                self._transformation_by_form[target].key, now_ms=now_ms, manual=False
            )
        return self._rotate_from_residence(target)

    def form_request_is_noop(self, form: str, action: ActionKey | None, switch_mode: str) -> bool:
        # While transitioning, selecting the outgoing form can queue a return.
        return (form == self._current_form and action is None
                and not (self.playing_form_switch and switch_mode == "transition"))

    def request_form(
        self,
        form: str,
        *,
        now_ms: int,
        hold_form: bool,
        switch_mode: str,
        action: ActionKey | None = None,
        music_resume_token: int | None = None,
    ) -> RuntimeCommand | None:
        if form not in self._form_map:
            raise KeyError(form)
        if self.form_request_is_noop(form, action, switch_mode):
            return None
        request = _PendingRequest(
            _RequestKind.FORM, form, True, hold_form, action,
            music_resume_token=music_resume_token if action is not None else None,
        )
        if self.playing_form_switch and switch_mode == "transition":
            return self._request_transition(request, now_ms)
        if switch_mode == "instant" or (form == self._current_form and not self.playing_sequence):
            return self._start_selected_request(request, form, now_ms)
        if self._selected_entry is not None and self._selected_entry.key == form and not self.exit_requested:
            self._selected_entry = replace(
                self._selected_entry, action=action if action is not None else self._selected_entry.action,
                music_resume_token=request.music_resume_token,
            )
            return None
        return self._request_transition(request, now_ms)

    def request_transformation(
        self,
        key: str,
        *,
        manual: bool,
        now_ms: int,
        hold_form: bool = False,
        switch_mode: str | None = None,
    ) -> RuntimeCommand | None:
        transformation = self._transformation_map[key]
        if not manual and (
            self.peer_rotation or transformation.from_form != self._current_form
            or not self.automatic_form_allowed(transformation.to_form)
        ):
            return None
        if manual and self.direct_form_switches and (
            switch_mode == "transition"
            or self.peer_rotation
            or transformation.from_form != self._default_form
        ):
            request = _PendingRequest(_RequestKind.TRANSFORMATION, key, manual, hold_form)
            if switch_mode == "instant":
                return self._start_selected_request(request, transformation.to_form, now_ms)
            return self._request_transition(request, now_ms)
        if manual and self._current_form != transformation.to_form:
            if switch_mode == "instant" and self._current_form != self._default_form:
                command = self._select_form(
                    transformation.to_form,
                    now_ms,
                    hold_form=hold_form,
                    action=transformation.enter_action,
                )
                return replace(
                    command,
                    started_kind=_RequestKind.TRANSFORMATION,
                    started_key=key,
                    started_manual=True,
                )
            if switch_mode == "transition":
                return self._request_transition(
                    _PendingRequest(_RequestKind.TRANSFORMATION, key, True, hold_form),
                    now_ms,
                )
        if self.busy:
            if manual:
                self._retire_music_request()
                self._pending = _PendingRequest(
                    _RequestKind.TRANSFORMATION, key, manual, hold_form=hold_form
                )
            return None

        if transformation.to_form == self._current_form:
            self._operation = _Operation.REPRESENTATIVE
            return RuntimeCommand(
                RuntimeCommandKind.PLAY,
                action=self._form_map[self._current_form].representative_action,
                started_kind=_RequestKind.TRANSFORMATION,
                started_key=key,
                started_manual=manual,
            )
        if self._current_form != self._default_form:
            if not manual:
                return self._request_transition(
                    _PendingRequest(_RequestKind.TRANSFORMATION, key, False), now_ms
                )
            current = self._transformation_by_form[self._current_form]
            self._pending = _PendingRequest(
                _RequestKind.TRANSFORMATION, key, manual, hold_form=hold_form
            )
            self._transformation = current
            self._operation = _Operation.EXIT
            self._manual_transition = manual
            self._stop_requested = False
            return RuntimeCommand(
                RuntimeCommandKind.PLAY,
                action=current.exit_action,
            )
        return self._start_transformation(
            transformation, now_ms, manual=manual, hold_form=hold_form
        )

    def request_sequence(
        self, key: str, *, manual: bool, now_ms: int, switch_mode: str | None = None
    ) -> RuntimeCommand | None:
        if not manual:
            return None
        sequence = self._sequence_map[key]
        if switch_mode == "instant":
            previous_form = self._current_form
            if self.peer_rotation or sequence.current_form_action:
                target = previous_form if sequence.current_form_action else self._default_form
                self._select_form(target, now_ms, hold_form=self._hold_form, action=None)
            else:
                self._reset(default_form=True)
            command = self._start_sequence(sequence, manual=True)
            return self._apply_form_change(command, previous_form)
        if switch_mode == "transition":
            return self._request_transition(
                _PendingRequest(_RequestKind.SEQUENCE, key, True), now_ms
            )
        if self.busy:
            self._retire_music_request()
            self._pending = _PendingRequest(_RequestKind.SEQUENCE, key, True)
            return None
        return self._start_sequence(sequence, manual=True)

    def action_finished(
        self,
        now_ms: int,
        resident_duration_ms: Callable[[ActionKey], int] | None = None,
        *,
        defer_exit: bool = False,
    ) -> RuntimeCommand:
        if self._operation is _Operation.ENTER:
            return self._enter_finished(now_ms, resident_duration_ms)
        if self._operation is _Operation.RESIDENT:
            return self._resident_finished(now_ms, resident_duration_ms, defer_exit=defer_exit)
        if self._operation is _Operation.EXIT:
            return self._exit_finished(now_ms)
        if self._operation is _Operation.SEQUENCE:
            return self._sequence_step_finished(now_ms)
        if self.playing_form_switch:
            return self._finish_form_switch(now_ms)
        self._operation = _Operation.IDLE
        self._ensure_idle_deadline(now_ms)
        return self._consume_pending(now_ms) or RuntimeCommand(RuntimeCommandKind.FINISH)

    def request_stop(self) -> RuntimeCommand | None:
        if self.busy:
            self._retire_music_request()
            self._manual_transition = True
            self._stop_requested = True
        return None

    def request_restore(self, now_ms: int = 0, *, manual: bool = True) -> RuntimeCommand | None:
        """Safely stop active work or exit an idle non-default form."""
        self._pending = None
        self._retire_music_request()
        self._restore_requested = True
        self._manual_transition = manual
        if self.busy:
            self._stop_requested = True
            return None
        if self._current_form == self._default_form:
            self._restore_requested = False
            return None

        if self.direct_form_switches:
            return self._request_transition(
                _PendingRequest(_RequestKind.FORM, self._default_form, manual, self._hold_form),
                now_ms,
            )
        transformation = self._transformation_by_form[self._current_form]
        self._transformation = transformation
        self._operation = _Operation.EXIT
        self._stop_requested = False
        return RuntimeCommand(
            RuntimeCommandKind.PLAY,
            action=transformation.exit_action,
        )

    def hard_cancel(self, now_ms: int = 0) -> tuple[RuntimeCommand, ...]:
        if self.peer_rotation:
            self._select_form(self._current_form, now_ms, hold_form=self._hold_form, action=None)
        else:
            hold_form = self._hold_form
            self._reset(default_form=True)
            if self.uses_weighted_rotation:
                self._hold_form = hold_form
                self._start_peer_residence(now_ms)
        return (
            RuntimeCommand(
                RuntimeCommandKind.CLEANUP,
                form=self._current_form,
            ),
        )

    def cancel_preserving_form(self, now_ms: int) -> None:
        self._select_form(self._current_form, now_ms, hold_form=self._hold_form, action=None)

    def showcase_transition(self, target: str, now_ms: int) -> RuntimeCommand:
        """Play one authored hop toward target without entering resident autoplay."""
        action, _, overlay = self._transition_clip(target)
        if action is None and self._current_form != self._default_form and target != self._default_form:
            exit_action, _, exit_overlay = self._transition_clip(self._default_form)
            if exit_action is not None:
                target, action, overlay = self._default_form, exit_action, exit_overlay
        if action is None:
            return self._select_form(target, now_ms, hold_form=self._hold_form, action=None)
        self._operation = _Operation.FORM_SWITCH
        self._manual_transition = False
        self._form_switch = _FormSwitch(target, None, overlay)
        return RuntimeCommand(RuntimeCommandKind.PLAY, action=action)

    def _select_form(
        self, form: str, now_ms: int, *, hold_form: bool, action: ActionKey | None,
        music_resume_token: int | None = None,
    ) -> RuntimeCommand:
        deadline = self._idle_exit_deadline_ms if form == self._current_form else None
        held_since_ms = self._held_since_ms
        was_held = self._hold_form
        self._reset(default_form=False)
        self._current_form = form
        if self.peer_rotation or self.uses_weighted_rotation:
            self._hold_form = was_held
            self._held_since_ms = held_since_ms
            self._idle_exit_deadline_ms = deadline
            self.set_hold_form(hold_form, now_ms)
            if deadline is None:
                self._start_peer_residence(now_ms)
        elif form != self._default_form:
            self._hold_form = hold_form
            minimum, maximum = self._residence_bounds(form)
            self._selected_residence_ms = self._rng.randint(minimum, maximum)
            if action is None:
                self._idle_exit_deadline_ms = now_ms + self._selected_residence_ms
        if action is not None:
            self._operation = _Operation.REPRESENTATIVE
        return RuntimeCommand(
            RuntimeCommandKind.SET_FORM, action=action, form=form,
            music_resume_token=music_resume_token if action is not None else None,
        )

    def _residence_bounds(self, form: str) -> tuple[int, int]:
        definition = self._form_map[form]
        if definition.min_duration_ms is not None and definition.max_duration_ms is not None:
            return definition.min_duration_ms, definition.max_duration_ms
        transformation = self._transformation_by_form.get(form)
        if transformation is not None:
            return transformation.min_duration_ms, transformation.max_duration_ms
        if self.peer_rotation:
            interactions = max(1, sum(action not in self._speaking_actions for action in definition.interaction_actions))
            return (
                min(_MAX_RESIDENCE_MS, interactions * _PEER_MIN_MS_PER_INTERACTION),
                min(_MAX_RESIDENCE_MS, interactions * _PEER_MAX_MS_PER_INTERACTION),
            )
        return 30_000, 60_000

    def _start_peer_residence(self, now_ms: int) -> None:
        if len(self._form_map) > 1:
            minimum, maximum = self._residence_bounds(self._current_form)
            self._idle_exit_deadline_ms = now_ms + self._rng.randint(minimum, maximum)
            if self._hold_form:
                self._held_since_ms = now_ms

    def _ensure_idle_deadline(self, now_ms: int) -> None:
        if self._idle_exit_deadline_ms is not None:
            return
        if self.peer_rotation or self.uses_weighted_rotation:
            self._start_peer_residence(now_ms)
        elif self._selected_residence_ms is not None:
            self._idle_exit_deadline_ms = now_ms + self._selected_residence_ms

    def _request_transition(
        self, request: _PendingRequest, now_ms: int
    ) -> RuntimeCommand | None:
        self._restore_requested = False
        request = replace(request, switch_mode="transition")
        switch = self._form_switch
        if (
            switch is not None
            and request.kind is not _RequestKind.SEQUENCE
            and self._request_target_form(request) == switch.target
        ):
            self._pending = None
            self._stop_requested = False
            self._manual_transition = request.manual
            self.set_hold_form(request.hold_form, now_ms)
            self._form_switch = replace(
                switch, action_after=request.action if request.action is not None else switch.action_after,
                music_resume_token=request.music_resume_token,
            )
            return None
        self._retire_music_request()
        local_sequence = (
            request.kind is _RequestKind.SEQUENCE and self._sequence_map[request.key].current_form_action
        )
        if self.playing_resident:
            if not self.direct_form_switches and not local_sequence:
                self._pending = request
                return self._begin_exit(self._require_transformation())
        elif self.busy:
            self._pending = request
            self._stop_requested = self._operation is _Operation.ENTER and not self.direct_form_switches
            return None
        if self.direct_form_switches or local_sequence:
            self._pending = None
            return self._start_direct_request(request, now_ms)
        if self._current_form != self._default_form:
            self._pending = request
            self._transformation = self._transformation_by_form[self._current_form]
            return self._begin_exit(self._transformation)
        return self._start_request(request, now_ms)

    def _retire_music_request(self) -> None:
        if self._pending is not None and self._pending.music_resume_token is not None:
            self._pending = replace(self._pending, music_resume_token=None)
        if self._form_switch is not None and self._form_switch.music_resume_token is not None:
            self._form_switch = replace(self._form_switch, music_resume_token=None)
        if self._selected_entry is not None and self._selected_entry.music_resume_token is not None:
            self._selected_entry = replace(self._selected_entry, music_resume_token=None)

    def _request_target_form(self, request: _PendingRequest) -> str:
        if request.kind is _RequestKind.SEQUENCE:
            if self._sequence_map[request.key].current_form_action:
                return self._current_form
            return self._default_form
        if request.kind is _RequestKind.TRANSFORMATION:
            return self._transformation_map[request.key].to_form
        return request.key

    def _start_direct_request(self, request: _PendingRequest, now_ms: int) -> RuntimeCommand:
        target = self._request_target_form(request)
        if target == self._current_form:
            return self._start_selected_request(request, target, now_ms)

        requested = (
            self._transformation_map[request.key]
            if request.kind is _RequestKind.TRANSFORMATION else None
        )
        if requested is not None and requested.from_form == self._current_form:
            action, entry, overlay = requested.enter_action, requested, False
        else:
            action, entry, overlay = self._transition_clip(target)
        through_default = action is None
        if through_default:
            target = self._default_form
            action, entry, overlay = self._transition_clip(target)
        if action is None:
            raise ValueError(f"no transition from {self._current_form} to {target}")
        if through_default or request.kind is _RequestKind.SEQUENCE:
            self._pending = request
        self._operation = _Operation.FORM_SWITCH
        self._manual_transition = request.manual
        self._form_switch = _FormSwitch(
            target, request.action if self._pending is None else None, overlay,
            request.music_resume_token if self._pending is None else None,
        )
        self._transformation = None
        self._stop_requested = False
        if request.kind is not _RequestKind.SEQUENCE:
            self.set_hold_form(request.hold_form, now_ms)
        return RuntimeCommand(
            RuntimeCommandKind.PLAY,
            action=action,
            started_kind=_RequestKind.TRANSFORMATION if entry is not None else None,
            started_key=entry.key if entry is not None else None,
            started_manual=request.manual if entry is not None else None,
        )

    def _start_selected_request(
        self, request: _PendingRequest, target: str, now_ms: int
    ) -> RuntimeCommand:
        if request.kind is _RequestKind.SEQUENCE:
            sequence = self._sequence_map[request.key]
            if sequence.current_form_action and self.playing_resident:
                self._select_form(target, now_ms, hold_form=self._hold_form, action=None)
            return self._start_sequence(sequence, manual=request.manual)
        action = request.action
        if request.kind is _RequestKind.TRANSFORMATION:
            action = (
                self._form_map[target].representative_action
                if target == self._current_form
                else self._transformation_map[request.key].enter_action
            )
        return self._select_form(
            target, now_ms, hold_form=request.hold_form, action=action,
            music_resume_token=request.music_resume_token,
        )

    def _transition_clip(
        self, target: str
    ) -> tuple[ActionKey | None, PetTransformationDefinition | None, bool]:
        forward = self._transformations_by_pair.get((self._current_form, target))
        if forward is not None:
            return forward.enter_action, forward, False
        reverse = self._transformations_by_pair.get((target, self._current_form))
        if reverse is not None:
            return reverse.exit_action, None, False
        if self._form_transition_effect is not None:
            return self._form_transition_effect.action, None, True
        return None, None, False

    def _finish_form_switch(self, now_ms: int) -> RuntimeCommand:
        switch = self._form_switch
        assert switch is not None
        previous_form = self._current_form
        pending = self._pending
        restore = self._restore_requested
        action = None if self._stop_requested else switch.action_after
        command = self._select_form(
            switch.target, now_ms, hold_form=self._hold_form, action=action,
            music_resume_token=switch.music_resume_token,
        )
        self._pending = pending
        if restore:
            next_command = self.request_restore(now_ms)
        elif action is None:
            next_command = self._consume_pending(now_ms)
        else:
            next_command = None
        return self._apply_form_change(next_command, previous_form) if next_command else command

    def _start_transformation(
        self,
        transformation: PetTransformationDefinition,
        now_ms: int,
        *,
        manual: bool,
        hold_form: bool = False,
    ) -> RuntimeCommand:
        self._transformation = transformation
        self._last_resident = None
        self._resident_started_ms = None
        self._resident_deadline_ms = (
            now_ms + self._rng.randint(
                transformation.min_duration_ms, transformation.max_duration_ms
            )
            if transformation.ramp_duration_ms is None
            else None
        )
        self._operation = _Operation.ENTER
        self._manual_transition = manual
        self._stop_requested = False
        self._restore_requested = False
        self._hold_form = bool(hold_form)
        return RuntimeCommand(
            RuntimeCommandKind.PLAY,
            action=transformation.enter_action,
            started_kind=_RequestKind.TRANSFORMATION,
            started_key=transformation.key,
            started_manual=manual,
        )

    def _enter_finished(
        self, now_ms: int, resident_duration_ms: Callable[[ActionKey], int] | None
    ) -> RuntimeCommand:
        transformation = self._require_transformation()
        self._current_form = transformation.to_form
        if self.direct_form_switches and self._pending is not None:
            previous_form = transformation.from_form
            self._operation = _Operation.IDLE
            self._transformation = None
            command = self._consume_pending(now_ms)
            if command is not None:
                return self._apply_form_change(command, previous_form)
        if self.exit_requested:
            return self._apply_form_change(
                self._begin_exit(transformation), transformation.from_form
            )
        if self._selected_entry is not None:
            pending = self._pending
            command = self._select_form(
                transformation.to_form,
                now_ms,
                hold_form=self._hold_form,
                action=self._selected_entry.action,
                music_resume_token=self._selected_entry.music_resume_token,
            )
            self._pending = pending
            if command.action is None:
                next_command = self._consume_pending(now_ms)
                if next_command is not None:
                    return self._apply_form_change(next_command, transformation.from_form)
            return command
        if self._hold_form and transformation.ramp_duration_ms is None:
            return self._hold_current_form(now_ms, previous_form=transformation.from_form)

        self._resident_started_ms = now_ms
        command = self._next_resident(transformation, now_ms, resident_duration_ms)
        return self._apply_form_change(command, transformation.from_form)

    def _resident_finished(
        self,
        now_ms: int,
        resident_duration_ms: Callable[[ActionKey], int] | None,
        *,
        defer_exit: bool = False,
    ) -> RuntimeCommand:
        transformation = self._require_transformation()
        if self.exit_requested:
            return self._begin_exit(transformation)
        if self._hold_form and transformation.ramp_duration_ms is None:
            return self._hold_current_form(now_ms, previous_form=self._current_form)
        if not self._hold_form and not defer_exit and self._should_exit(transformation, now_ms):
            return self._end_automatic_residence(transformation, now_ms)
        return self._next_resident(transformation, now_ms, resident_duration_ms, defer_exit=defer_exit)

    def _begin_exit(self, transformation: PetTransformationDefinition) -> RuntimeCommand:
        self._operation = _Operation.EXIT
        # A resident clip inherits audio priority, not the original entry's user intent.
        self._manual_transition = self._stop_requested and self._manual_transition
        self._stop_requested = False
        return RuntimeCommand(RuntimeCommandKind.PLAY, action=transformation.exit_action)

    def _rotate_from_residence(self, target: str) -> RuntimeCommand:
        if target != self._default_form:
            change = self._transformation_by_form[target]
            self._pending = _PendingRequest(_RequestKind.TRANSFORMATION, change.key, False)
        self._transformation = self.current_transformation
        assert self._transformation is not None
        return self._begin_exit(self._transformation)

    def _end_automatic_residence(
        self, transformation: PetTransformationDefinition, now_ms: int
    ) -> RuntimeCommand:
        if not self.uses_weighted_rotation:
            return self._begin_exit(transformation)
        target = self._choose_rotation_form()
        if target != self._current_form:
            if self._automatic_switch_mode == "instant":
                return self._select_form(target, now_ms, hold_form=False, action=None)
            if self.direct_form_switches:
                return self._start_direct_request(
                    _PendingRequest(_RequestKind.FORM, target, False, switch_mode="transition"),
                    now_ms,
                )
            return self._rotate_from_residence(target)
        command = self._hold_current_form(now_ms, previous_form=self._current_form)
        self._start_peer_residence(now_ms)
        return command

    def _should_exit(self, transformation: PetTransformationDefinition, now_ms: int) -> bool:
        ramp = transformation.ramp_duration_ms
        if ramp is None:
            return now_ms >= self._require_resident_deadline()

        elapsed = self._resident_elapsed(now_ms)
        if elapsed < transformation.min_duration_ms:
            return False
        if elapsed >= transformation.max_duration_ms:
            return True
        initial = transformation.exit_chance_after_min
        final = transformation.exit_chance_after_ramp
        assert initial is not None and final is not None
        progress = min(1.0, (elapsed - transformation.min_duration_ms) / ramp) if ramp else 1.0
        chance = round(initial + (final - initial) * progress)
        return chance > 0 and self._rng.randint(1, 100) <= chance

    def _next_resident(
        self,
        transformation: PetTransformationDefinition,
        now_ms: int,
        resident_duration_ms: Callable[[ActionKey], int] | None,
        *,
        defer_exit: bool = False,
    ) -> RuntimeCommand:
        action = self._choose_resident(transformation)
        if action is None:
            deadline = self._resident_deadline_ms
            if deadline is None:
                deadline = now_ms + max(1, transformation.max_duration_ms - self._resident_elapsed(now_ms))
            command = self._hold_current_form(now_ms, previous_form=self._current_form)
            self._idle_exit_deadline_ms = deadline
            return command
        if transformation.ramp_duration_ms is not None and not (self._hold_form or defer_exit):
            if resident_duration_ms is None:
                raise ValueError("progressive residence requires finite action durations")
            if (
                self._resident_elapsed(now_ms) + resident_duration_ms(action)
                > transformation.max_duration_ms
            ):
                return self._end_automatic_residence(transformation, now_ms)
        self._last_resident = action
        self._operation = _Operation.RESIDENT
        return RuntimeCommand(RuntimeCommandKind.PLAY, action=action)

    def _resident_elapsed(self, now_ms: int) -> int:
        assert self._resident_started_ms is not None
        return max(0, now_ms - self._resident_started_ms)

    def _hold_current_form(self, now_ms: int, *, previous_form: str) -> RuntimeCommand:
        self._operation = _Operation.IDLE
        self._transformation = None
        self._resident_deadline_ms = None
        self._resident_started_ms = None
        self._last_resident = None
        pending = self._consume_pending(now_ms)
        return self._apply_form_change(
            pending or RuntimeCommand(RuntimeCommandKind.FINISH), previous_form
        )

    def _exit_finished(self, now_ms: int) -> RuntimeCommand:
        previous_form = self._current_form
        pending = self._pending
        self._reset(default_form=True)
        self._pending = pending
        pending_command = self._consume_pending(now_ms)
        if pending_command is not None:
            return self._apply_form_change(pending_command, previous_form)
        if self.uses_weighted_rotation:
            self._start_peer_residence(now_ms)
        return RuntimeCommand(
            RuntimeCommandKind.SET_FORM,
            form=self._default_form,
        )

    def _start_sequence(
        self, sequence: PetSequenceDefinition, *, manual: bool
    ) -> RuntimeCommand:
        self._sequence_steps = deque(sequence.steps_for(self._current_form))
        self._operation = _Operation.SEQUENCE
        self._stop_requested = False
        self._restore_requested = False
        if not self.peer_rotation and not self.uses_weighted_rotation and not sequence.current_form_action:
            self._hold_form = False
            self._idle_exit_deadline_ms = None
        if not sequence.current_form_action:
            self._selected_residence_ms = None
        command = self._step_command(self._sequence_steps[0])
        return RuntimeCommand(
            command.kind,
            action=command.action,
            form=command.form,
            repeat_count=command.repeat_count,
            hold_ms=command.hold_ms,
            started_kind=_RequestKind.SEQUENCE,
            started_key=sequence.key,
            started_manual=manual,
        )

    def _sequence_step_finished(self, now_ms: int) -> RuntimeCommand:
        previous_form = self._current_form
        completed = self._sequence_steps.popleft()
        if completed.form_after is not None:
            self._current_form = completed.form_after
        if (self.peer_rotation or self.uses_weighted_rotation) and self._current_form != previous_form:
            self._start_peer_residence(now_ms)

        take_restore = completed.safe_stop_after and self._restore_requested and self.direct_form_switches
        if self._stop_requested and completed.safe_stop_after and not take_restore:
            return self.hard_cancel(now_ms)[0]

        take_pending = completed.safe_stop_after and self._transition_at_sequence_boundary
        if self._sequence_steps and not (take_pending or take_restore):
            command = self._step_command(self._sequence_steps[0])
            return self._apply_form_change(command, previous_form)

        self._sequence_steps.clear()
        self._operation = _Operation.IDLE
        self._stop_requested = False
        self._ensure_idle_deadline(now_ms)
        if self._restore_requested:
            self._restore_requested = False
            if self.direct_form_switches:
                command = self.request_restore(now_ms) or RuntimeCommand(RuntimeCommandKind.FINISH)
                return self._apply_form_change(command, previous_form)
            if self._current_form == self._default_form:
                return RuntimeCommand(RuntimeCommandKind.FINISH)
            transformation = self._transformation_by_form[self._current_form]
            self._transformation = transformation
            self._operation = _Operation.EXIT
            return RuntimeCommand(
                RuntimeCommandKind.SET_FORM,
                action=transformation.exit_action,
                form=self._current_form,
            )
        pending_command = self._consume_pending(now_ms)
        if pending_command is not None:
            return self._apply_form_change(pending_command, previous_form)
        if self._current_form != previous_form:
            return RuntimeCommand(
                RuntimeCommandKind.SET_FORM,
                form=self._current_form,
            )
        return RuntimeCommand(RuntimeCommandKind.FINISH)

    def _consume_pending(self, now_ms: int) -> RuntimeCommand | None:
        pending = self._pending
        self._pending = None
        if pending is None:
            return None
        if self.direct_form_switches and pending.switch_mode == "transition":
            return self._request_transition(pending, now_ms)
        if pending.kind is _RequestKind.FORM:
            if pending.key == self._current_form:
                return self._start_selected_request(pending, pending.key, now_ms)
            return self.request_form(
                pending.key,
                now_ms=now_ms,
                hold_form=pending.hold_form,
                switch_mode="transition",
                action=pending.action,
                music_resume_token=pending.music_resume_token,
            )
        if pending.kind is _RequestKind.TRANSFORMATION:
            return self.request_transformation(
                pending.key,
                manual=pending.manual,
                now_ms=now_ms,
                hold_form=pending.hold_form,
                switch_mode=pending.switch_mode,
            )
        return self.request_sequence(
            pending.key,
            manual=pending.manual,
            now_ms=now_ms,
            switch_mode=pending.switch_mode,
        )

    def _start_request(self, pending: _PendingRequest, now_ms: int) -> RuntimeCommand | None:
        if pending.kind is _RequestKind.FORM:
            if pending.key == self._default_form:
                if pending.action is None:
                    return None
                return self._select_form(
                    pending.key, now_ms, hold_form=False, action=pending.action,
                    music_resume_token=pending.music_resume_token,
                )
            command = self._start_transformation(
                self._transformation_by_form[pending.key],
                now_ms,
                manual=True,
                hold_form=pending.hold_form,
            )
            self._selected_entry = pending
            return command
        if pending.kind is _RequestKind.TRANSFORMATION:
            return self._start_transformation(
                self._transformation_map[pending.key],
                now_ms,
                manual=pending.manual,
                hold_form=pending.hold_form,
            )
        return self._start_sequence(self._sequence_map[pending.key], manual=pending.manual)

    def _step_command(self, step: PetSequenceStep) -> RuntimeCommand:
        return RuntimeCommand(
            RuntimeCommandKind.PLAY,
            action=step.action_id,
            repeat_count=step.repeat_count,
            hold_ms=step.hold_ms,
        )

    def _apply_form_change(
        self, command: RuntimeCommand, previous_form: str
    ) -> RuntimeCommand:
        if command.kind is RuntimeCommandKind.SET_FORM:
            return command
        if self._current_form == previous_form:
            return command
        return replace(command, kind=RuntimeCommandKind.SET_FORM, form=self._current_form)

    def _choose_resident(
        self, transformation: PetTransformationDefinition
    ) -> ActionKey | None:
        choices = tuple(
            (choice.action_id, weight)
            for choice in transformation.resident_actions
            if choice.action_id not in self._speaking_actions
            if (weight := self._action_weights.get(choice.action_id, choice.weight)) > 0
        )
        if not choices:
            return None
        if transformation.avoid_resident_repeat and self._last_resident is not None:
            choices = tuple(
                choice for choice in choices if choice[0] != self._last_resident
            ) or choices
        if transformation.ramp_duration_ms is not None:
            target = self._rng.randint(1, sum(weight for _, weight in choices))
            for action, weight in choices:
                target -= weight
                if target <= 0:
                    return action
            raise RuntimeError("could not choose a resident action")
        return self._rng.choices(
            [action for action, _ in choices],
            weights=[weight for _, weight in choices],
            k=1,
        )[0]

    def _require_transformation(self) -> PetTransformationDefinition:
        if self._transformation is None:
            raise RuntimeError("transformation phase has no definition")
        return self._transformation

    def _require_resident_deadline(self) -> int:
        if self._resident_deadline_ms is None:
            raise RuntimeError("resident phase has no deadline")
        return self._resident_deadline_ms

    def _reset(self, *, default_form: bool) -> None:
        if default_form:
            self._current_form = self._default_form
        self._operation = _Operation.IDLE
        self._transformation = None
        self._resident_deadline_ms = None
        self._resident_started_ms = None
        self._last_resident = None
        self._sequence_steps.clear()
        self._pending = None
        self._manual_transition = False
        self._stop_requested = False
        self._restore_requested = False
        self._hold_form = False
        self._held_since_ms = None
        self._selected_entry = None
        self._selected_residence_ms = None
        self._idle_exit_deadline_ms = None
        self._form_switch = None

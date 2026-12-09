"""Manifest-only tuning metadata shared by settings, playback and the control room."""

from __future__ import annotations

from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
import re
from typing import TYPE_CHECKING

from .models import (ActionRole, PetActionDefinition, PetDefinition, PetFormDefinition,
                     PetSequenceDefinition, PetTransformationDefinition)

if TYPE_CHECKING:
    from .settings import PetOverrides


def scripted_weight_override(
    definition: PetTransformationDefinition | PetSequenceDefinition, form: str,
    action_weights: Mapping[str, int], automatic_form_allowed: Callable[[str], bool],
) -> int | None:
    if isinstance(definition, PetTransformationDefinition):
        if not automatic_form_allowed(definition.to_form):
            return 0
        actions = (definition.enter_action,)
    else:
        steps = definition.steps_for(form)
        if any(step.form_after and not automatic_form_allowed(step.form_after) for step in steps):
            return 0
        actions = tuple(step.action_id for step in steps)
    if any(action_weights.get(action) == 0 for action in actions):
        return 0
    return action_weights.get(definition.key, action_weights.get(actions[0]))


def form_weight_defaults(forms: Iterable[PetFormDefinition], default_form: str) -> dict[str, int]:
    ordered = sorted((f.key for f in forms), key=lambda key: key != default_form)
    if not ordered:
        return {}
    base, remainder = divmod(100, len(ordered))
    return {key: max(1, base + (index < remainder)) for index, key in enumerate(ordered)}


@dataclass(frozen=True)
class TuningRow:
    ids: tuple[str, ...]
    label: str
    form: str
    role: str
    bucket: str | None
    audio_ids: tuple[str, ...] = ()
    command_kind: str = "action"
    fixed_label: str = ""
    fixed_mass: int = 0


def _paired_label(left: PetActionDefinition, right: PetActionDefinition) -> str:
    # Strip only the direction, preserving names such as “紫纱御风”.
    for direction, label in (("左", left.label), ("右", right.label)):
        for marker in ("·" + direction, "（" + direction + "）", "向" + direction, direction):
            if marker in label:
                return label.replace(marker, "", 1).strip(" ·") + "（左/右）"
    return left.label + "（左/右）"


class TuningCatalog:
    """Describe every physical action, without opening or decoding the atlas."""

    def __init__(self, pet: PetDefinition):
        self.pet = pet
        self._speaking_actions = pet.speaking_action_ids
        self.form_defaults = form_weight_defaults(pet.forms, pet.default_form)
        self.action_defaults: dict[str, int] = {}
        self._forms = {f.key: f for f in pet.forms}
        self._form_action_defaults: dict[str, dict[str, int]] = {f.key: {} for f in pet.forms}
        self._transformations = {event.key: event for event in pet.transformations}
        self._actions = {str(a.action_id): a for a in pet.actions}
        self._owners: dict[str, set[str]] = {key: set() for key in self._actions}
        self._pairs: dict[tuple[str, str], tuple[str, str]] = {}
        self._flight: set[str] = set()
        self._transitions: set[str] = set()
        self._resident: dict[tuple[str, str], int] = {}
        self._movement: set[tuple[str, str]] = set()
        self._index_forms()
        self._index_transitions()
        self._index_sequence_clips()
        self._index_directional_clips()
        self._unweighted = {f.key for f in pet.forms if not any(
            self._resident.get((f.key, str(k)), self._actions[str(k)].autoplay_weight)
            for k in f.interaction_actions if k != f.idle_action and k not in self._flight
            and k not in self._speaking_actions
            and (not pet.form_transition_effect or k != pet.form_transition_effect.action)
        )}
        self.rows = tuple(self._make_rows())
        self.mute_ids = frozenset(
            key for row in self.rows if row.audio_ids for key in row.ids
        )

    def defaults_for(self, form: str) -> dict[str, int]:
        return self._form_action_defaults[form]

    def action_matches_default(self, key: str, value: int) -> bool:
        return all(weights[key] == value for weights in self._form_action_defaults.values() if key in weights)

    def pool_weight(self, row: TuningRow, overrides: PetOverrides, *, auto_form_switch_enabled: bool) -> int:
        """Unrounded mass in this form and bucket, before transient cooldown/geometry checks."""
        if row.bucket is None:
            return 0
        if row.bucket == "movement" and self._forms[row.form].allow_wander is False:
            return 0
        tuned_forms = self.form_defaults | overrides.form_weights
        has_form_tuning = bool(overrides.form_weights) and any(tuned_forms.values())
        if row.fixed_label:
            if row.role == "transition" and (not auto_form_switch_enabled or has_form_tuning):
                return 0
            return row.fixed_mass
        if row.command_kind == "transformation":
            if not auto_form_switch_enabled:
                return 0
            definition = self._transformations[row.ids[0]]
            def form_allowed(key):
                return not has_form_tuning or tuned_forms[key] > 0
            weight = scripted_weight_override(definition, row.form, overrides.action_weights, form_allowed)
            return definition.autoplay.weight if weight is None else weight
        defaults = self.defaults_for(row.form)
        return sum(overrides.action_weights.get(k, defaults[k]) for k in row.ids)

    def _set_default(self, form: str, key: str, weight: int):
        self._form_action_defaults[form][key] = weight
        self.action_defaults.setdefault(key, weight)

    def _own(self, form: str, *ids: str | None):
        for key in ids:
            if key is not None:
                self._owners[str(key)].add(form)

    def _pair(self, form: str, left: str | None, right: str | None):
        if left and right and left != right:
            pair = (str(left), str(right))
            for key in pair:
                self._pairs[form, key] = pair

    def _index_forms(self):
        has_bound_bursts = any(f.burst_left_action or f.burst_right_action for f in self.pet.forms)
        for f in self.pet.forms:
            self._own(f.key, f.idle_action, f.gaze_action, f.representative_action, *f.interaction_actions)
            self._pair(f.key, f.move_left_action, f.move_right_action)
            self._pair(f.key, f.burst_left_action, f.burst_right_action)
            moves = [self._actions[str(k)] for k in (*f.move_actions_for(-1), *f.move_actions_for(1))]
            bursts = [self._actions[str(k)] for k in (f.burst_left_action, f.burst_right_action) if k]
            if not has_bound_bursts:
                directions = {self._actions[k].direction for k in (f.move_left_action, f.move_right_action)
                              if k and self._actions[k].autoplay_weight > 0}
                bursts = [a for a in self.pet.actions
                          if a.role == ActionRole.BURST_MOVE and a.direction in directions]
            if len(bursts) == 2 and bursts[0].direction == -bursts[1].direction:
                left, right = sorted(bursts, key=lambda a: a.direction)
                self._pair(f.key, left.action_id, right.action_id)
            for a in (*moves, *bursts):
                key = str(a.action_id)
                self._movement.add((f.key, key))
                self._own(f.key, key, a.takeoff_action, a.land_action)
                self._flight.update(str(clip) for clip in (a.takeoff_action, a.land_action) if clip)
            if f.move_left_action and f.move_right_action:
                left, right = self._actions[f.move_left_action], self._actions[f.move_right_action]
                self._pair(f.key, left.takeoff_action, right.takeoff_action)
                self._pair(f.key, left.land_action, right.land_action)
            extras = set(f.extra_move_left_actions + f.extra_move_right_actions)
            for a in moves:
                if a.action_id not in extras or a.mirror_of not in extras:
                    continue
                left, right = sorted((a, self._actions[a.mirror_of]), key=lambda item: item.direction)
                for left_id, right_id in (
                    (left.action_id, right.action_id),
                    (left.takeoff_action, right.takeoff_action),
                    (left.land_action, right.land_action),
                ):
                    if (f.key, left_id) not in self._pairs and (f.key, right_id) not in self._pairs:
                        self._pair(f.key, left_id, right_id)

    def _index_directional_clips(self):
        # A pack can list its flight helpers even when its ordinary move has no weight or binding.
        for key, action in self._actions.items():
            if not key.endswith("Left"):
                continue
            right = key.removesuffix("Left") + "Right"
            if right not in self._actions:
                continue
            if re.search(r"(?:^(?:takeoff|land)|Takeoff|Land)Left$", key):
                self._flight.update((key, right))
            elif action.role not in {ActionRole.MOVE, ActionRole.BURST_MOVE}:
                continue
            left_forms = self._owners[key] or {self.pet.default_form}
            right_forms = self._owners[right] or {self.pet.default_form}
            for form in left_forms & right_forms:
                if (form, key) not in self._pairs and (form, right) not in self._pairs:
                    self._pair(form, key, right)

    def _index_transitions(self):
        for t in self.pet.transformations:
            self._own(t.from_form, t.enter_action)
            self._own(t.to_form, t.exit_action)
            self._transitions.update((str(t.enter_action), str(t.exit_action)))
            for choice in t.resident_actions:
                self._own(t.to_form, choice.action_id)
                if self.pet.form_rotation_mode != "peerUniform":
                    self._resident[t.to_form, str(choice.action_id)] = choice.weight
        if self.pet.form_transition_effect:
            overlay = str(self.pet.form_transition_effect.action)
            self._transitions.add(overlay)
            self._own(self.pet.default_form, overlay)

    def _index_sequence_clips(self):
        # Sequence-only clips inherit the last unambiguous form in their script.
        for seq in self.pet.sequences:
            for origin, steps in (seq.form_steps or {self.pet.default_form: seq.steps}).items():
                form = origin
                for step in steps:
                    owners = self._owners[str(step.action_id)]
                    if not owners:
                        self._own(form, step.action_id)
                    elif len(owners) == 1:
                        form = next(iter(owners))
                    form = step.form_after or form

    def _action_row(self, f: PetFormDefinition, ids: tuple[str, ...]) -> TuningRow:
        a = self._actions[ids[0]]
        label = a.label if len(ids) == 1 else _paired_label(a, self._actions[ids[1]])
        key = ids[0]
        fixed = ""
        mass = 0
        bucket = None
        if key == f.idle_action or a.role == ActionRole.IDLE:
            role, fixed = "idle", "待机常驻"
            mass = self._resident.get((f.key, key), 0)
            if mass:
                bucket = "interaction"
        elif key == f.gaze_action or a.role == ActionRole.GAZE:
            role, fixed = "gaze", "方向注视"
        elif key in self._flight:
            role, fixed = "flight", "起落衔接"
        elif key in self._transitions:
            role, fixed = "transition", "换形过渡"
            if key in f.interaction_actions and self.pet.form_rotation_mode != "peerUniform":
                mass = a.autoplay_weight or int(f.key in self._unweighted)
                if mass:
                    bucket = "interaction"
        elif (f.key, key) in self._movement:
            role = "burst" if a.role == ActionRole.BURST_MOVE else "move"
            bucket = "movement"
        elif key in f.interaction_actions or (f.key, key) in self._resident:
            role, bucket = "interaction", "interaction"
        else:
            role, fixed = "manual", "手动播放"
        if bucket and not fixed:
            for k in ids:
                action = self._actions[k]
                weight = self._resident.get((f.key, k), action.autoplay_weight)
                authored_wander = f.allow_wander
                if authored_wander is None:
                    authored_wander = any(self._actions[str(bound)].autoplay_weight > 0 for bound in (
                        *f.move_actions_for(-1), *f.move_actions_for(1), f.burst_left_action, f.burst_right_action,
                    ) if bound)
                if (not weight and authored_wander and action.role == ActionRole.MOVE
                        and len(f.move_actions_for(action.direction)) <= 1):
                    weight = 1
                if not weight and role == "interaction" and f.key in self._unweighted:
                    weight = 1
                self._set_default(f.key, k, weight)
        return TuningRow(ids, label, f.key, role, bucket,
                         tuple(k for k in ids if self._actions[k].audio_path), fixed_label=fixed,
                         fixed_mass=mass)

    def _make_rows(self):
        for f in self.pet.forms:
            seen: set[str] = set()
            rows = []
            for key in self._actions:
                if key in seen or key in self._speaking_actions or f.key not in (self._owners[key] or {self.pet.default_form}):
                    continue
                pair = self._pairs.get((f.key, key), (key,))
                ids = tuple(k for k in pair if k not in self._speaking_actions
                            and f.key in (self._owners[k] or {self.pet.default_form}))
                seen.update(ids)
                rows.append(self._action_row(f, ids))
            yield from sorted(rows, key=lambda row: (bool(row.fixed_label), row.role != "interaction"))
            for event in self.pet.transformations:
                if (event.autoplay is None or self.pet.form_rotation_mode == "peerUniform"
                        or event.from_form != f.key or event.autoplay.bucket == "form"):
                    continue
                self._set_default(f.key, event.key, event.autoplay.weight)
                yield TuningRow((event.key,), event.label, f.key, "transformation",
                                "script:" + event.autoplay.bucket, command_kind="transformation")
            # Preserve saved sequence weights during settings normalization.
            for event in self.pet.sequences:
                if event.autoplay is None or (self.pet.form_rotation_mode == "peerUniform"
                                              and not event.current_form_action):
                    continue
                applies_to_form = f.key in event.form_steps if event.form_steps else f.key == self.pet.default_form
                if applies_to_form:
                    self._set_default(f.key, event.key, event.autoplay.weight)

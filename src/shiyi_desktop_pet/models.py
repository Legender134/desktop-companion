from bisect import bisect_right
from functools import cached_property
from itertools import accumulate
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from pathlib import Path
from typing import TYPE_CHECKING, ClassVar

from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QImage

from .hit_zones import HitZoneDefinition

if TYPE_CHECKING:
    from .music_pack import MusicPackDefinition
    from .persona import PetPersonaDefinition
    from .voice_pack import VoicePackDefinition


class ActionId(StrEnum):
    IDLE = "idle"
    RUN_RIGHT = "running-right"
    RUN_LEFT = "running-left"
    WAVE = "waving"
    JUMP = "jumping"
    BELLY_FLOP = "failed"
    EXPECT = "waiting"
    PATROL = "running"
    CURIOUS = "review"
    RANDOM = "random"


class ActionRole(StrEnum):
    """Runtime behavior supplied by a data-only action definition."""

    IDLE = "idle"
    MOVE = "move"
    INTERACTION = "interaction"
    BURST_MOVE = "burstMove"
    GAZE = "gaze"


ActionKey = ActionId | str


def is_manual_only_action(pet_id: str, action: ActionKey) -> bool:
    """Zero autoplay weight alone still allows chat and user weight overrides."""
    return pet_id == "yuanyao" and action == "ghostUnveil"


@dataclass(frozen=True)
class VideoAtlasDefinition:
    path: Path
    codec: str
    layout: str = "stackedPremulAlpha"
    bit_depth: int = 8
    color_range: str = "full"
    fps: float = 60.0
    frame_count: int = 1
    hitmask_path: Path | None = None


@dataclass(frozen=True)
class PetAtlasDefinition:
    key: str
    path: Path
    cell_width: int
    cell_height: int
    row_strips: tuple[Path, ...] = ()
    video: VideoAtlasDefinition | None = None


@dataclass(frozen=True)
class PetActionLayerDefinition:
    atlas_id: str
    row: int
    start_column: int
    anchor_x: int
    anchor_y: int
    offset_x: int = 0
    offset_y: int = 0
    scale_percent: int = 100
    opacity_percent: int = 100
    hit_test: bool = False
    optional_in_simplified: bool = False
    frame_map: tuple[int | None, ...] | None = None


@dataclass(frozen=True)
class PetActionDefinition:
    """Pet-specific presentation and behavior for one atlas animation."""

    key: str
    action_id: ActionKey
    label: str
    autoplay_weight: int
    spec: "AnimationSpec | None" = None
    role: ActionRole = ActionRole.INTERACTION
    direction: int = 0
    show_in_menu: bool = True
    include_in_showcase: bool = True
    cooldown_ms: int = 0
    autoplay_group: str = ""
    min_distance: int = 0
    travel_start_frame: int | None = None
    travel_end_frame: int | None = None
    travel_distance_ratio: float | None = None
    max_vertical_ratio: float | None = None
    mirror_of: ActionKey | None = None
    layers: tuple[PetActionLayerDefinition, ...] = ()
    audio_path: Path | None = None
    audio_volume: float = 0.75
    audio_loop: bool = False
    takeoff_action: ActionKey | None = None
    land_action: ActionKey | None = None
    speaking_only: bool = False
    pixel_ratio: float | None = None
    wide_canvas: bool = False
    interaction_rect: tuple[float, float, float, float] | None = None


@dataclass(frozen=True)
class PetFormDefinition:
    key: str
    label: str
    idle_action: ActionKey
    move_right_action: ActionKey | None
    move_left_action: ActionKey | None
    gaze_action: ActionKey | None
    representative_action: ActionKey
    interaction_actions: tuple[ActionKey, ...]
    allow_wander: bool | None = None
    burst_right_action: ActionKey | None = None
    burst_left_action: ActionKey | None = None
    min_duration_ms: int | None = None
    max_duration_ms: int | None = None
    speaking_action: ActionKey | None = None
    extra_move_right_actions: tuple[ActionKey, ...] = ()
    extra_move_left_actions: tuple[ActionKey, ...] = ()
    hit_zones: tuple[HitZoneDefinition, ...] | None = None

    def move_actions_for(self, direction: int) -> tuple[ActionKey, ...]:
        if direction == 1 and self.move_right_action is not None:
            return (self.move_right_action, *self.extra_move_right_actions)
        if direction == -1 and self.move_left_action is not None:
            return (self.move_left_action, *self.extra_move_left_actions)
        return ()

    def burst_action_for(self, direction: int) -> ActionKey | None:
        if direction == 1:
            return self.burst_right_action
        if direction == -1:
            return self.burst_left_action
        return None

    def movement_definitions(
        self, direction: int, actions: Mapping[ActionKey, PetActionDefinition], *,
        has_form_bursts: bool, include_burst: bool = True,
    ) -> tuple[PetActionDefinition, ...]:
        moves = tuple(actions[key] for key in self.move_actions_for(direction))
        if not include_burst:
            return moves
        if has_form_bursts:
            burst = self.burst_action_for(direction)
            return (*moves, actions[burst]) if burst is not None else moves
        if not moves or moves[0].autoplay_weight <= 0:
            return moves
        bursts = (
            action for action in actions.values()
            if action.role is ActionRole.BURST_MOVE and action.direction == direction
        )
        return (*moves, *bursts)


@dataclass(frozen=True)
class PetFormTransitionEffect:
    action: ActionKey
    swap_frame: int


@dataclass(frozen=True)
class PetAutoplayDefinition:
    bucket: str
    weight: int
    min_delay_ms: int
    max_delay_ms: int
    cooldown_groups: tuple[str, ...]


@dataclass(frozen=True)
class PetTransformationDefinition:
    key: str
    label: str
    from_form: str
    to_form: str
    enter_action: ActionKey
    resident_actions: tuple["PetStateActionChoice", ...]
    exit_action: ActionKey
    min_duration_ms: int
    max_duration_ms: int
    show_in_menu: bool
    autoplay: PetAutoplayDefinition | None = None
    ramp_duration_ms: int | None = None
    exit_chance_after_min: int | None = None
    exit_chance_after_ramp: int | None = None
    avoid_resident_repeat: bool = False


@dataclass(frozen=True)
class PetCooldownGroupDefinition:
    key: str
    cooldown_ms: int


@dataclass(frozen=True)
class PetSequenceStep:
    action_id: ActionKey
    repeat_count: int
    hold_ms: int
    form_after: str | None
    safe_stop_after: bool


@dataclass(frozen=True)
class PetSequenceDefinition:
    key: str
    label: str
    show_in_menu: bool
    steps: tuple[PetSequenceStep, ...]
    autoplay: PetAutoplayDefinition | None = None
    current_form_action: str | None = None
    form_steps: Mapping[str, tuple[PetSequenceStep, ...]] | None = None

    def steps_for(self, form: str) -> tuple[PetSequenceStep, ...]:
        return self.form_steps[form] if self.form_steps is not None else self.steps


@dataclass(frozen=True)
class PetStateActionChoice:
    """One weighted animation available while a pet form is resident."""

    action_id: ActionKey
    weight: int


@dataclass(frozen=True)
class PetDefinition:
    sprite_version: ClassVar[int] = 4

    pet_id: str
    display_name: str
    description: str
    manifest_path: Path
    is_bundled: bool
    icon_frame: tuple[int, int]
    actions: tuple[PetActionDefinition, ...]
    atlases: tuple[PetAtlasDefinition, ...]
    forms: tuple[PetFormDefinition, ...]
    default_form: str
    transformations: tuple[PetTransformationDefinition, ...] = ()
    cooldown_groups: tuple[PetCooldownGroupDefinition, ...] = ()
    sequences: tuple[PetSequenceDefinition, ...] = ()
    icon_atlas: str | None = None
    gaze_anchor_ratio: tuple[float, float] = (0.5, 0.5)
    digit_shortcuts: tuple[tuple[int, ActionKey], ...] = ()
    form_transition_effect: PetFormTransitionEffect | None = None
    form_rotation_mode: str = "hubDefault"
    burst_footprint_width: int | None = None
    pixel_ratio: float = 1.0
    is_hd_pack: bool = False
    pack_tier: str = "standard"
    voice_pack: "VoicePackDefinition | None" = None
    music_pack: "MusicPackDefinition | None" = None
    installed_addons: tuple[str, ...] = ()
    hit_zones: tuple[HitZoneDefinition, ...] = ()
    persona: "PetPersonaDefinition | None" = None

    def collect_action_forms(self) -> dict[ActionKey, tuple[str, ...]]:
        """Index every action owned by each form, including transformation and movement phases."""
        actions = {action.action_id: action for action in self.actions}
        has_form_bursts = any(form.burst_right_action or form.burst_left_action for form in self.forms)
        owners: dict[ActionKey, list[str]] = {}
        for form in self.forms:
            bound = {
                form.idle_action, form.gaze_action, form.representative_action, form.speaking_action,
                *form.interaction_actions,
            }
            for direction in (-1, 1):
                for move in form.movement_definitions(direction, actions, has_form_bursts=has_form_bursts):
                    bound.update((move.action_id, move.takeoff_action, move.land_action))
            for transformation in self.transformations:
                if transformation.from_form == form.key:
                    bound.add(transformation.enter_action)
                if transformation.to_form == form.key:
                    bound.update(choice.action_id for choice in transformation.resident_actions)
                    bound.add(transformation.exit_action)
            for key in bound - {None}:
                owners.setdefault(key, []).append(form.key)
        if not has_form_bursts:
            for action in self.actions:
                if action.role is ActionRole.BURST_MOVE:
                    owners.setdefault(action.action_id, [self.default_form])
        return {key: tuple(forms) for key, forms in owners.items()}

    @property
    def auxiliary_action_ids(self) -> frozenset[ActionKey]:
        """Animation phases and reserved speech that are part of another operation."""
        helpers = set(self.speaking_action_ids)
        if self.form_transition_effect is not None:
            helpers.add(self.form_transition_effect.action)
        for transformation in self.transformations:
            helpers.update((transformation.enter_action, transformation.exit_action))
        for action in self.actions:
            helpers.update(phase for phase in (action.takeoff_action, action.land_action) if phase is not None)
        return frozenset(helpers)

    def chat_actions_by_form(self) -> dict[str, tuple[ActionKey, ...]]:
        """Resolve chat motions from the definition without loading animation frames."""
        helpers = self.auxiliary_action_ids
        finite_interactions = {
            action.action_id for action in self.actions
            if action.role is ActionRole.INTERACTION
            and action.spec is not None
            and action.spec.loops is not None
            and action.action_id not in helpers
            and not is_manual_only_action(self.pet_id, action.action_id)
        }
        return {
            form.key: tuple(dict.fromkeys(
                action for action in form.interaction_actions
                if action != form.idle_action and action in finite_interactions
            ))
            for form in self.forms
        }

    @property
    def spritesheet_path(self) -> Path:
        return self.atlases[0].path

    @property
    def has_voice(self) -> bool:
        return self.voice_pack is not None and bool(self.voice_pack.clips)

    @property
    def has_music(self) -> bool:
        return self.music_pack is not None and bool(self.music_pack.forms)

    @property
    def speaking_action_ids(self) -> frozenset[ActionKey]:
        actions = {action.action_id for action in self.actions if action.speaking_only}
        actions.update(form.speaking_action for form in self.forms if form.speaking_action is not None)
        if self.voice_pack is not None:
            actions.update(self.voice_pack.speaking_action_ids)
        return frozenset(actions)


@dataclass(frozen=True)
class AnimationSpec:
    row: int
    frame_count: int
    frame_ms: int
    loops: int | None
    hold_ms: int = 0
    movement: int = 0
    start_column: int = 0
    frame_durations: tuple[int, ...] | None = None

    @property
    def durations(self) -> tuple[int, ...]:
        return self.frame_durations or (self.frame_ms,) * self.frame_count

    @cached_property
    def _boundaries(self) -> tuple[int, ...]:
        return tuple(accumulate(self.frame_durations or ()))

    @property
    def cycle_ms(self) -> int:
        return self._boundaries[-1] if self.frame_durations else self.frame_ms * self.frame_count

    def frame_start_ms(self, frame_index: int) -> int:
        if not 0 <= frame_index <= self.frame_count:
            raise ValueError("frame index is outside the animation")
        if self.frame_durations and frame_index:
            return self._boundaries[frame_index - 1]
        return self.frame_ms * frame_index

    def frame_index_at(self, elapsed_ms: int) -> int:
        offset = max(0, elapsed_ms) % self.cycle_ms
        if self.frame_durations:
            return bisect_right(self._boundaries, offset)
        return offset // self.frame_ms

    def ms_until_next_frame(self, elapsed_ms: int) -> int:
        """Return milliseconds remaining from *elapsed_ms* until the next frame boundary."""
        cycle = self.cycle_ms
        if cycle <= 0:
            return max(1, self.frame_ms)
        if self.frame_durations is None:
            step = max(1, self.frame_ms)
            rem = step - (max(0, elapsed_ms) % step)
            return rem if rem > 0 else step
        offset = max(0, elapsed_ms) % cycle
        return self._boundaries[bisect_right(self._boundaries, offset)] - offset


@dataclass(frozen=True)
class FrameAsset:
    image: QImage
    row: int
    column: int
    variant: str = ""


@dataclass(frozen=True)
class RenderedFrame:
    image: QImage
    body_image: QImage
    body_rect: QRect
    anchor: QPoint
    identity: tuple[object, ...]
    pixel_ratio: float = 1.0
    cacheable: bool = True
    native_size: tuple[int, int] | None = None
    mirrored: bool = False
    canonical_x_flipped: bool = False

    @property
    def action_identity(self) -> tuple[object, ...]:
        identity = self.identity
        while len(identity) == 2 and identity[0] == "form-cleanup" and isinstance(identity[1], tuple):
            identity = identity[1]
        return identity

    def body_only(self) -> "RenderedFrame":
        if self.native_size is not None:
            body_rect = QRect(0, 0, self.body_rect.width(), self.body_rect.height())
            native_size: tuple[int, int] | None = (self.body_rect.width(), self.body_rect.height())
        else:
            body_rect = self.body_image.rect()
            native_size = None
        return RenderedFrame(
            self.body_image, self.body_image, body_rect,
            self.anchor - self.body_rect.topLeft(), ("form-cleanup", self.identity),
            self.pixel_ratio, self.cacheable, native_size, self.mirrored,
            self.canonical_x_flipped,
        )

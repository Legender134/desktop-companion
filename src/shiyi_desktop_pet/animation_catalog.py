from __future__ import annotations

from collections import Counter, OrderedDict
from threading import Lock
from types import MappingProxyType
from typing import ClassVar

from PySide6.QtCore import QRect, Qt
from PySide6.QtGui import QImage, QPainter

from ._animation_atlas import AtlasFrameError, _AtlasCache, _AtlasInspection, _frame_angles
from ._animation_layers import (
    _LayeredAnimationFrames, _layer_position, _local_frame_index, _scaled_layer_size,
)
from ._pet_pack_files import _MAX_ATLAS_DIMENSION, _MAX_ATLAS_PIXELS
from .constants import KEY_TO_ACTION
from .models import (
    ActionId,
    ActionKey,
    ActionRole,
    AnimationSpec,
    FrameAsset,
    PetActionDefinition,
    PetFormDefinition,
    PetTransformationDefinition,
    RenderedFrame,
)
from .pet_registry import PetDefinition, PetRegistry
from .resource_locator import resource_root


_RENDERED_ACTION_CACHE_LIMIT = 4
_RENDERED_ACTION_CACHE_PIXELS = 96_000_000
_RENDERED_FRAME_CACHE_LIMIT = 160
_RENDERED_FRAME_CACHE_PIXELS = 160_000_000
_ASYNC_PRELOAD_ATLAS_PIXELS = 16_000_000
_ASYNC_PRELOAD_STRIP_PIXELS = 2_000_000
_RESIDENT_LOOP_BYTES = 128 * 1024 * 1024


def _seconds(milliseconds: int) -> str:
    value = milliseconds / 1000.0
    return f"{value:.2f}".rstrip("0").rstrip(".")


def _action_timing_text(spec: AnimationSpec) -> str:
    durations = spec.durations
    if len(set(durations)) == 1:
        frame_text = (
            f"{spec.frame_count} 帧，每帧 {durations[0]} 毫秒"
            f"（约 {1000 / durations[0]:.1f} 帧/秒）"
        )
    else:
        average = spec.cycle_ms / spec.frame_count
        frame_text = (
            f"{spec.frame_count} 帧，单帧 {min(durations)}–{max(durations)} 毫秒"
            f"（平均 {average:.0f} 毫秒/帧，约 {1000 / average:.1f} 帧/秒）"
        )
    if spec.loops is None:
        playback = f"单轮 {_seconds(spec.cycle_ms)} 秒并持续循环"
    else:
        total_ms = spec.cycle_ms * spec.loops + spec.hold_ms
        playback = f"播放 {spec.loops} 轮，总时长约 {_seconds(total_ms)} 秒"
        if spec.hold_ms:
            playback += f"（其中末帧停留 {_seconds(spec.hold_ms)} 秒）"
    return f"{frame_text}；{playback}"


def _nominal_weight_text(weight: int, total: int, pool_name: str) -> str:
    if weight <= 0:
        return f"不会进入{pool_name}的自动候选池"
    percentage = weight / max(1, total) * 100
    return (
        f"{pool_name}基础权重为 {weight}/{max(1, total)}"
        f"（全部候选均可用时约 {percentage:.1f}%）"
    )


def _frame_pixels(frame: RenderedFrame) -> int:
    pixels = frame.image.width() * frame.image.height()
    if frame.body_image is not frame.image:
        pixels += frame.body_image.width() * frame.body_image.height()
    return pixels


def _rendered_pixels(frames: tuple[RenderedFrame, ...]) -> int:
    return sum(_frame_pixels(frame) for frame in frames)


class AnimationCatalog(_LayeredAnimationFrames):
    """Validated frames and semantic actions from a desktop-pet pack."""

    sprite_version: ClassVar[int] = PetDefinition.sprite_version
    pixel_ratio: float = 1.0
    is_hd_pack: bool = False
    pack_tier: str = "standard"

    def __init__(
        self, definition: PetDefinition, *, inspected_atlases: _AtlasInspection | None = None
    ):
        if not definition.atlases:
            raise ValueError("pet pack must define at least one atlas")
        first_atlas = definition.atlases[0]
        self.icon_atlas = definition.icon_atlas or first_atlas.key
        self._atlas_cache = _AtlasCache(
            definition, self.icon_atlas, inspected_atlases=inspected_atlases
        )
        self._atlas_dimensions = self._atlas_cache.dimensions
        self._atlas_definitions = self._atlas_cache.definitions
        self._icon_image = self._atlas_cache.icon()
        self._atlas_size = self._atlas_dimensions[first_atlas.key]
        self.columns = self._atlas_size[0] // first_atlas.cell_width
        self.rows = self._atlas_size[1] // first_atlas.cell_height

        self.pet_id = definition.pet_id
        self.manifest_path = definition.manifest_path
        self.display_name = definition.display_name
        self.icon_frame = definition.icon_frame
        self.gaze_anchor_ratio = definition.gaze_anchor_ratio
        self.default_form = definition.default_form
        self.form_rotation_mode = definition.form_rotation_mode
        self.burst_footprint_width = definition.burst_footprint_width
        self.pixel_ratio = max(1.0, float(definition.pixel_ratio))
        self.is_hd_pack = bool(definition.is_hd_pack)
        self.pack_tier = definition.pack_tier if definition.pack_tier in {"standard", "hd", "uhd"} else (
            "hd" if self.is_hd_pack else "standard"
        )
        self.voice_pack = definition.voice_pack
        self.music_pack = definition.music_pack
        self._speaking_actions = definition.speaking_action_ids
        self.form_transition_effect = definition.form_transition_effect
        self._overlay_action = self.form_transition_effect.action if self.form_transition_effect else None
        self._last_transition_frame: RenderedFrame | None = None
        self.forms = definition.forms
        self.has_form_bursts = any(form.burst_right_action or form.burst_left_action for form in self.forms)
        self.transformations = definition.transformations
        self.sequences = definition.sequences
        self.cooldown_groups = definition.cooldown_groups
        self._form_map = {form.key: form for form in self.forms}
        entrance_counts = Counter(item.enter_action for item in self.transformations)
        self._transformation_by_enter_action = {
            item.enter_action: item
            for item in self.transformations
            if entrance_counts[item.enter_action] == 1
        }
        self._action_map = {action.action_id: action for action in definition.actions}
        self._action_definitions = definition.actions
        self._validate_transition_canvases()
        self._forms_by_action = self._collect_action_forms()
        self._rendered_actions: OrderedDict[
            tuple[ActionKey, str], tuple[RenderedFrame, ...]
        ] = OrderedDict()
        self._rendered_frame_cache: OrderedDict[
            tuple[ActionKey, str, int], RenderedFrame
        ] = OrderedDict()
        self._rendered_frame_pixels = 0
        self._last_streamed_frame = None
        self._frame_cache_lock = Lock()
        self._frame_cache_generation = 0

        default_form = self._form_map[self.default_form]
        first_interaction = next((
            action for action in default_form.interaction_actions if not self.is_speaking_action(action)
        ), None)
        shortcuts = {
            digit: action for digit, action in definition.digit_shortcuts
            if not self.is_speaking_action(action)
        }
        fallback = {
            1: default_form.idle_action,
            2: default_form.move_right_action,
            3: default_form.move_left_action,
            0: ActionId.RANDOM,
        }
        for digit, request in KEY_TO_ACTION.items():
            action = fallback.get(digit, first_interaction)
            if digit not in fallback and request in self._action_map and not self.is_speaking_action(request):
                action = request
            if action is not None and not self.is_speaking_action(action):
                shortcuts.setdefault(digit, action)
        self.digit_shortcuts = MappingProxyType(shortcuts)

    @classmethod
    def load_default(cls) -> "AnimationCatalog":
        return cls.load_pet("shiyi")

    @classmethod
    def load_pet(cls, pet_id: str) -> "AnimationCatalog":
        snapshot = PetRegistry(resource_root() / "pets", None).refresh()
        definition = snapshot.by_id(pet_id)
        if definition is None:
            raise ValueError(f"unknown pet: {pet_id}")
        return cls.load_definition(definition)

    @classmethod
    def load_definition(
        cls, definition: PetDefinition, *, inspected_atlases: _AtlasInspection | None = None
    ) -> "AnimationCatalog":
        return cls(definition, inspected_atlases=inspected_atlases)

    @property
    def idle_action(self) -> ActionKey:
        return self.idle_action_for(self.default_form)

    @property
    def supports_gaze(self) -> bool:
        return self.supports_gaze_for(self.default_form)

    @property
    def has_transformations(self) -> bool:
        return bool(self.transformations)

    @property
    def has_sequences(self) -> bool:
        return bool(self.sequences)

    @property
    def has_optional_effects(self) -> bool:
        return any(
            layer.optional_in_simplified
            for action in self._action_definitions
            for layer in action.layers
        )

    @property
    def has_audio(self) -> bool:
        return any(
            action.audio_path is not None for action in self._action_definitions
        )

    @property
    def has_voice(self) -> bool:
        return self.voice_pack is not None and bool(self.voice_pack.clips)

    @property
    def has_music(self) -> bool:
        return self.music_pack is not None and bool(self.music_pack.forms)

    @property
    def form_keys(self) -> tuple[str, ...]:
        return tuple(self._form_map)

    def _form_definition(self, form_key: str) -> PetFormDefinition:
        try:
            return self._form_map[form_key]
        except KeyError as error:
            raise ValueError(f"unknown form: {form_key}") from error

    def idle_action_for(self, form_key: str) -> ActionKey:
        return self._form_definition(form_key).idle_action

    def speaking_action_for(self, form_key: str) -> ActionKey | None:
        return self._form_definition(form_key).speaking_action

    def is_speaking_action(self, action: ActionKey) -> bool:
        return action in self._speaking_actions

    def base_body_size(self, form_key: str) -> tuple[int, int]:
        """Return the logical idle body size in pixels for the given form."""
        idle = self.idle_action_for(form_key)
        layer = next(layer for layer in self.definition(idle).layers if layer.hit_test)
        atlas = self._atlas_definitions[layer.atlas_id]
        width, height = _scaled_layer_size(atlas.cell_width, atlas.cell_height, layer.scale_percent)
        if self.pixel_ratio == 1.0:
            return width, height
        return max(1, round(width / self.pixel_ratio)), max(1, round(height / self.pixel_ratio))

    def supports_gaze_for(self, form_key: str) -> bool:
        return self._form_definition(form_key).gaze_action is not None

    @property
    def look_degrees(self) -> tuple[float, ...]:
        return self.look_degrees_for(self.default_form)

    def look_degrees_for(self, form_key: str) -> tuple[float, ...]:
        action = self._form_definition(form_key).gaze_action
        return _frame_angles(self.spec(action).frame_count) if action is not None else ()

    @property
    def manual_look_degrees(self) -> tuple[float, ...]:
        return self.manual_look_degrees_for(self.default_form)

    def manual_look_degrees_for(self, form_key: str) -> tuple[float, ...]:
        degrees = self.look_degrees_for(form_key)
        return degrees[::max(1, len(degrees) // 16)]

    def look_frame_for(
        self, form_key: str, degrees: float, effects_quality: str = "full"
    ) -> RenderedFrame:
        action = self._form_definition(form_key).gaze_action
        if action is None:
            raise ValueError("direction must be a supported gaze step")
        angles = self.look_degrees_for(form_key)
        index = self._look_index(angles, degrees)
        return self.rendered_frame(action, index, effects_quality)

    @staticmethod
    def _look_index(angles: tuple[float, ...], degrees: float) -> int:
        if not angles or not 0.0 <= degrees < 360.0:
            raise ValueError("direction must be a supported gaze step")
        step = 360.0 / len(angles)
        index = round(degrees / step)
        if abs(degrees - index * step) > 1e-6:
            raise ValueError("direction must be a supported gaze step")
        return index % len(angles)

    def bound_burst_for(self, form_key: str, direction: int) -> ActionKey | None:
        form = self._form_definition(form_key)
        if direction == 1:
            return form.burst_right_action
        if direction == -1:
            return form.burst_left_action
        return None

    def movement_actions_for(
        self, form_key: str, direction: int, *, include_burst: bool = True
    ) -> tuple[PetActionDefinition, ...]:
        form = self._form_definition(form_key)
        if direction == 1:
            action = form.move_right_action
        elif direction == -1:
            action = form.move_left_action
        else:
            return ()
        primary = (self.definition(action),) if action is not None else ()
        if not include_burst:
            return primary
        if self.has_form_bursts:
            burst = self.bound_burst_for(form_key, direction)
            return (*primary, self.definition(burst)) if burst is not None else primary
        if not primary or primary[0].autoplay_weight <= 0:
            return primary
        return (
            *primary,
            *(
                definition
                for definition in self._action_definitions
                if definition.role is ActionRole.BURST_MOVE and definition.direction == direction
            ),
        )

    def allows_wander_for(self, form_key: str) -> bool:
        form = self._form_definition(form_key)
        if form.allow_wander is not None:
            return form.allow_wander
        return any(
            self.definition(action).autoplay_weight > 0
            for action in (
                form.move_left_action, form.move_right_action,
                form.burst_left_action, form.burst_right_action,
            )
            if action is not None
        )

    def interaction_actions_for(self, form_key: str) -> tuple[ActionKey, ...]:
        actions = self._form_definition(form_key).interaction_actions
        return tuple(
            action for action in actions
            if action != self._overlay_action and not self.is_speaking_action(action)
        )

    def representative_action_for(self, form_key: str) -> ActionKey:
        return self._form_definition(form_key).representative_action

    def _collect_action_forms(self) -> dict[ActionKey, tuple[str, ...]]:
        owners: dict[ActionKey, list[str]] = {}
        for form in self.forms:
            actions = {
                form.idle_action,
                form.gaze_action,
                form.representative_action,
                form.speaking_action,
                *form.interaction_actions,
            }
            for direction in (-1, 1):
                for movement in self.movement_actions_for(form.key, direction):
                    actions.update((movement.action_id, movement.takeoff_action, movement.land_action))
            for transformation in self.transformations:
                if transformation.from_form == form.key:
                    actions.add(transformation.enter_action)
                if transformation.to_form == form.key:
                    actions.update(choice.action_id for choice in transformation.resident_actions)
                    actions.add(transformation.exit_action)
            for action in actions - {None}:
                owners.setdefault(action, []).append(form.key)

        for definition in self._action_definitions:
            if not self.has_form_bursts and definition.role is ActionRole.BURST_MOVE:
                owners.setdefault(definition.action_id, [self.default_form])
        return {action: tuple(forms) for action, forms in owners.items()}

    def form_for_action(
        self, action: ActionKey, current_form: str | None = None
    ) -> str | None:
        """Use the active form when the pack shares an action across forms."""
        owners = self.forms_for_action(action)
        if current_form in owners:
            return current_form
        if self.default_form in owners:
            return self.default_form
        return next(iter(owners), None)

    def forms_for_action(self, action: ActionKey) -> tuple[str, ...]:
        return self._forms_by_action.get(action, ())

    @property
    def action_ids(self) -> tuple[ActionKey, ...]:
        return tuple(self._action_map)

    @property
    def atlas_size(self) -> tuple[int, int]:
        return self._atlas_size

    def frames(self, action: ActionKey) -> tuple[FrameAsset, ...]:
        rendered = self.rendered_frames(action)
        return tuple(
            self._frame_asset(action, index, frame)
            for index, frame in enumerate(rendered)
        )

    def _frame_asset(self, action: ActionKey, index: int, frame: RenderedFrame) -> FrameAsset:
        definition = self.definition(action)
        body = next(layer for layer in definition.layers if layer.hit_test)
        local_index = body.frame_map[index] if body.frame_map is not None else index
        row, column = (
            self._cell_coordinates(body, local_index)
            if local_index is not None
            else (body.row, body.start_column)
        )
        variant = f"mirror:{action}" if definition.mirror_of is not None else ""
        return FrameAsset(frame.body_image, row, column, variant)

    @staticmethod
    def _check_effects_quality(effects_quality: str) -> None:
        if effects_quality not in {"full", "simplified"}:
            raise ValueError("effects quality must be full or simplified")

    def rendered_frame(
        self, action: ActionKey, index: int, effects_quality: str = "full"
    ) -> RenderedFrame:
        """Compose a single frame for playback, with a bounded cache of recent frames."""
        return self._get_rendered_frame(action, index, effects_quality, retain=True)

    def _get_rendered_frame(
        self, action: ActionKey, index: int, effects_quality: str, *, retain: bool
    ) -> RenderedFrame:
        self._check_effects_quality(effects_quality)
        if type(index) is not int or not 0 <= index < self.spec(action).frame_count:
            raise IndexError(f"frame {index} is outside action {action}")
        action_key = (action, effects_quality)
        key = (action, effects_quality, index)
        with self._frame_cache_lock:
            cached_action = self._rendered_actions.get(action_key)
            if cached_action is not None:
                self._rendered_actions.move_to_end(action_key)
                return cached_action[index]
            frame = self._rendered_frame_cache.get(key)
            if frame is not None:
                self._rendered_frame_cache.move_to_end(key)
                return frame
            if self._last_streamed_frame is not None and self._last_streamed_frame[0] == key:
                return self._last_streamed_frame[1]
            generation = self._frame_cache_generation
        frame = self._compose_frame(action, index, effects_quality)
        if not retain:
            return frame
        pixels = _frame_pixels(frame)
        with self._frame_cache_lock:
            if generation != self._frame_cache_generation or key in self._rendered_frame_cache:
                return frame
            # Large cycles stream through the separate sized surface LRU. Keep
            # just the most recent native frame when the cycle exceeds this budget.
            if pixels * self.spec(action).frame_count > _RENDERED_FRAME_CACHE_PIXELS:
                self._last_streamed_frame = key, frame
                return frame
            while self._rendered_frame_cache and (
                len(self._rendered_frame_cache) >= _RENDERED_FRAME_CACHE_LIMIT
                or self._rendered_frame_pixels + pixels > _RENDERED_FRAME_CACHE_PIXELS
            ):
                _, oldest = self._rendered_frame_cache.popitem(last=False)
                self._rendered_frame_pixels -= _frame_pixels(oldest)
            self._rendered_frame_cache[key] = frame
            self._rendered_frame_pixels += pixels
        return frame

    def rendered_frames(
        self, action: ActionKey, effects_quality: str = "full"
    ) -> tuple[RenderedFrame, ...]:
        """Materialize an action's complete, anchor-aligned frame tuple."""
        self._check_effects_quality(effects_quality)
        cache_key = (action, effects_quality)
        with self._frame_cache_lock:
            if cache_key in self._rendered_actions:
                self._rendered_actions.move_to_end(cache_key)
                return self._rendered_actions[cache_key]
            generation = self._frame_cache_generation
        rendered = self._compose_frames(action, effects_quality)
        pixels = _rendered_pixels(rendered)
        if pixels > _RENDERED_ACTION_CACHE_PIXELS:
            return rendered
        with self._frame_cache_lock:
            if generation != self._frame_cache_generation or cache_key in self._rendered_actions:
                return rendered
            cached_pixels = sum(
                _rendered_pixels(frames) for frames in self._rendered_actions.values()
            )
            while self._rendered_actions and (
                len(self._rendered_actions) >= _RENDERED_ACTION_CACHE_LIMIT
                or cached_pixels + pixels > _RENDERED_ACTION_CACHE_PIXELS
            ):
                _, oldest = self._rendered_actions.popitem(last=False)
                cached_pixels -= _rendered_pixels(oldest)
            self._rendered_actions[cache_key] = rendered
        return rendered

    @staticmethod
    def _check_transition_canvas(width: int, height: int) -> None:
        if not (
            0 < width <= _MAX_ATLAS_DIMENSION
            and 0 < height <= _MAX_ATLAS_DIMENSION
            and width * height <= _MAX_ATLAS_PIXELS
        ):
            raise ValueError(
                f"formTransitionEffect canvas {width:,} × {height:,} exceeds supported dimensions"
            )

    def _transition_action_bounds(self, action: ActionKey, index: int) -> tuple[int, int, int, int]:
        definition = self.definition(action)
        rects = []
        for layer in definition.layers:
            if _local_frame_index(layer, index) is None:
                continue
            atlas = self._atlas_definitions[layer.atlas_id]
            width, height = _scaled_layer_size(atlas.cell_width, atlas.cell_height, layer.scale_percent)
            self._check_transition_canvas(width, height)
            x, y = _layer_position(layer)
            rects.append((x, y, x + width, y + height))
        if not rects:
            raise ValueError(f"formTransitionEffect action {action} frame {index} has no rendered layers")
        left = min(rect[0] for rect in rects)
        top = min(rect[1] for rect in rects)
        right = max(rect[2] for rect in rects)
        bottom = max(rect[3] for rect in rects)
        if any(abs(bound) > 2**31 - 1 for bound in (left, top, right, bottom)):
            raise ValueError(f"formTransitionEffect action {action} exceeds Qt's coordinate range")
        if definition.mirror_of is not None:
            left, right = -right, -left
        return left, top, right, bottom

    def _validate_transition_canvases(self) -> None:
        effect = self.form_transition_effect
        if effect is None or len(self.forms) < 2:
            return
        idle_bounds = {
            self._transition_action_bounds(form.idle_action, 0) for form in self.forms
        }
        # Simplified quality drops layers, so its bounds fit inside full quality.
        for index in range(self.spec(effect.action).frame_count):
            left, top, right, bottom = self._transition_action_bounds(effect.action, index)
            for idle_left, idle_top, idle_right, idle_bottom in idle_bounds:
                self._check_transition_canvas(
                    max(right, idle_right) - min(left, idle_left),
                    max(bottom, idle_bottom) - min(top, idle_top),
                )

    def transition_frame(
        self, from_form: str, to_form: str, index: int, effects_quality: str = "full"
    ) -> RenderedFrame:
        """Draw the authored effect over idle frame zero, sharing one world anchor."""
        return self._get_transition_frame(from_form, to_form, index, effects_quality, retain=True)

    def _get_transition_frame(
        self, from_form: str, to_form: str, index: int, effects_quality: str, *, retain: bool
    ) -> RenderedFrame:
        effect = self.form_transition_effect
        if effect is None or not 0 <= index < self.spec(effect.action).frame_count:
            raise ValueError("transition frame is outside the configured formTransitionEffect")
        identity = self.frame_request_key(effect.action, index, effects_quality, overlay=(from_form, to_form))
        with self._frame_cache_lock:
            previous = self._last_transition_frame
            if previous is not None and previous.identity == identity:
                return previous
            generation = self._frame_cache_generation
        form = from_form if index < effect.swap_frame else to_form
        idle = self.rendered_frame(self.idle_action_for(form), 0, effects_quality)
        overlay = (
            self.rendered_frame(effect.action, index, effects_quality) if retain
            else self._get_rendered_frame(effect.action, index, effects_quality, retain=False)
        )
        idle_rect = QRect(-idle.anchor, idle.image.size())
        overlay_rect = QRect(-overlay.anchor, overlay.image.size())
        bounds = idle_rect.united(overlay_rect)
        origin = bounds.topLeft()
        try:
            self._check_transition_canvas(bounds.width(), bounds.height())
            image = QImage(bounds.size(), QImage.Format.Format_ARGB32_Premultiplied)
            if image.isNull():
                raise ValueError("could not allocate the formTransitionEffect canvas")
        except ValueError as error:
            atlas_id = self.definition(effect.action).layers[0].atlas_id
            raise AtlasFrameError(atlas_id, error) from error
        image.fill(Qt.GlobalColor.transparent)
        with QPainter(image) as painter:
            painter.drawImage(idle_rect.topLeft() - origin, idle.image)
            painter.drawImage(overlay_rect.topLeft() - origin, overlay.image)
        frame = RenderedFrame(
            image, idle.body_image, idle.body_rect.translated(idle_rect.topLeft() - origin),
            -origin, identity, self.pixel_ratio,
        )
        if retain:
            with self._frame_cache_lock:
                if generation == self._frame_cache_generation:
                    self._last_transition_frame = frame
        return frame

    def frame_request_key(
        self, action: ActionKey, index: int, effects_quality: str = "full", *,
        overlay: tuple[str, str] | None = None,
    ) -> tuple[object, ...]:
        """Return the rendered identity without touching atlas pixels."""
        if overlay is not None:
            effect = self.form_transition_effect
            if effect is None:
                raise ValueError("formTransitionEffect is not configured")
            return self.pet_id, "formTransitionEffect", *overlay, effect.action, index, effects_quality
        layers = tuple(
            (layer.atlas_id, local_index)
            for layer in self.definition(action).layers
            if (effects_quality != "simplified" or not layer.optional_in_simplified)
            and (local_index := _local_frame_index(layer, index)) is not None
        )
        return self.pet_id, action, effects_quality, index, layers

    def preload_frame(
        self, action: ActionKey, index: int, effects_quality: str = "full", *,
        overlay: tuple[str, str] | None = None,
    ) -> RenderedFrame:
        """Compose a frame for the sized surface cache without duplicating native cache entries."""
        if overlay is not None:
            return self._get_transition_frame(*overlay, index, effects_quality, retain=False)
        return self._get_rendered_frame(action, index, effects_quality, retain=False)

    def streams_action(self, action: ActionKey) -> bool:
        """Whether playback should avoid waiting for cold frames or scaling on the GUI."""
        definition = self.definition(action)
        spec = self.spec(action)
        if spec.frame_count <= 1:
            return False
        fast = spec.cycle_ms < spec.frame_count * 33
        for layer in definition.layers:
            aid = layer.atlas_id
            if self._atlas_cache.has_row_strips(aid):
                if self._atlas_cache.strip_pixel_size(aid) >= _ASYNC_PRELOAD_STRIP_PIXELS or (
                    self.pixel_ratio > 1 and fast
                ):
                    return True
            elif self.pixel_ratio > 1 and self._atlas_cache.pixel_size(aid) >= _ASYNC_PRELOAD_ATLAS_PIXELS:
                return True
        return False

    def prefers_resident_surfaces(
        self, action: ActionKey, scale_percent: int, screen_dpr: float
    ) -> bool:
        """Reserve reuse priority for idle or movement cycles with a modest byte footprint."""
        definition = self.definition(action)
        if definition.role not in {ActionRole.IDLE, ActionRole.MOVE}:
            return False
        bounds = QRect()
        body_pixels = 0
        for layer in definition.layers:
            atlas = self._atlas_definitions[layer.atlas_id]
            width, height = _scaled_layer_size(atlas.cell_width, atlas.cell_height, layer.scale_percent)
            bounds = bounds.united(QRect(*_layer_position(layer), width, height))
            if layer.hit_test:
                body_pixels = width * height
        ratio = scale_percent / 100 * screen_dpr / self.pixel_ratio
        scaled_pixels = max(1, round(bounds.width() * ratio)) * max(1, round(bounds.height() * ratio))
        native_pixels = bounds.width() * bounds.height() + body_pixels
        return (scaled_pixels + native_pixels) * self.spec(action).frame_count * 4 <= _RESIDENT_LOOP_BYTES

    def needs_async_preload(
        self, action: ActionKey, effects_quality: str = "full"
    ) -> bool:
        """Return True when *action* requires decoding a large non-resident HD atlas or strip."""
        with self._frame_cache_lock:
            if (action, effects_quality) in self._rendered_actions:
                return False
            if (action, effects_quality, 0) in self._rendered_frame_cache:
                return False
        definition = self._action_map.get(action)
        if definition is None:
            return False
        for layer in definition.layers:
            if (
                effects_quality == "simplified"
                and layer.optional_in_simplified
                and not layer.hit_test
            ):
                continue
            aid = layer.atlas_id
            if self._atlas_cache.has_row_strips(aid):
                local_idx = _local_frame_index(layer, 0)
                if local_idx is None:
                    continue
                row, _ = self._cell_coordinates(layer, local_idx)
                large = self._atlas_cache.strip_pixel_size(aid) >= _ASYNC_PRELOAD_STRIP_PIXELS
                if (self.pixel_ratio > 1 or large) and not self._atlas_cache.is_cell_resident(aid, row):
                    return True
            elif (
                self.pixel_ratio > 1 and self._atlas_cache.pixel_size(aid) >= _ASYNC_PRELOAD_ATLAS_PIXELS
                and not self._atlas_cache.is_resident(aid)
            ):
                return True
        return False

    def preload_action_atlases(
        self, action: ActionKey, effects_quality: str = "full"
    ) -> None:
        """Decode missing starting row strips (or full atlases) for *action* off the GUI thread."""
        definition = self._action_map.get(action)
        if definition is None:
            return
        seen_rows: set[tuple[str, int]] = set()
        seen_full: set[str] = set()
        for layer in definition.layers:
            if (
                effects_quality == "simplified"
                and layer.optional_in_simplified
                and not layer.hit_test
            ):
                continue
            aid = layer.atlas_id
            if self._atlas_cache.has_row_strips(aid):
                local_idx = _local_frame_index(layer, 0)
                if local_idx is None:
                    continue
                row, _ = self._cell_coordinates(layer, local_idx)
                if (aid, row) in seen_rows:
                    continue
                seen_rows.add((aid, row))
                try:
                    self._atlas_cache.preload_row(aid, row)
                except (OSError, ValueError) as error:
                    raise AtlasFrameError(aid, error) from error
            else:
                if aid in seen_full:
                    continue
                seen_full.add(aid)
                try:
                    self._atlas_cache.preload(aid)
                except (OSError, ValueError) as error:
                    raise AtlasFrameError(aid, error) from error

    def upcoming_rows_for_action(
        self,
        action: ActionKey,
        frame_index: int,
        effects_quality: str = "full",
        *,
        lookahead_frames: int | None = None,
    ) -> tuple[tuple[str, int], ...]:
        """Return the next non-resident (atlas_id, row) strip needed within *lookahead_frames*."""
        definition = self._action_map.get(action)
        if definition is None or definition.spec is None:
            return ()
        frame_count = definition.spec.frame_count
        if frame_count <= 1:
            return ()
        layers = tuple(
            layer for layer in definition.layers
            if self._atlas_cache.has_row_strips(layer.atlas_id)
            and (effects_quality != "simplified" or not layer.optional_in_simplified or layer.hit_test)
        )
        if not layers:
            return ()
        if lookahead_frames is None:
            lookahead_frames = min(64, max(1, round(600 * frame_count / definition.spec.cycle_ms)))
        upcoming = []
        checked: set[tuple[str, int]] = set()
        for idx in self.upcoming_frame_indices(action, frame_index, lookahead_frames=lookahead_frames):
            for layer in layers:
                aid = layer.atlas_id
                local_idx = _local_frame_index(layer, idx)
                if local_idx is None:
                    continue
                row, _ = self._cell_coordinates(layer, local_idx)
                key = (aid, row)
                if key in checked:
                    continue
                checked.add(key)
                if not self._atlas_cache.is_cell_resident(aid, row) and not self._atlas_cache.row_pending(aid, row):
                    upcoming.append(key)
                    if len(upcoming) == 6:
                        return tuple(upcoming)
        return tuple(upcoming)

    def upcoming_frame_indices(
        self, action: ActionKey, frame_index: int, *, loop: bool | None = None, lookahead_frames: int = 5
    ) -> tuple[int, ...]:
        spec = self.spec(action)
        if loop is None:
            loop = spec.loops != 1 or self.is_speaking_action(action)
        ahead = range(frame_index + 1, frame_index + 1 + min(lookahead_frames, spec.frame_count - 1))
        return tuple(index % spec.frame_count for index in ahead if loop or index < spec.frame_count)

    def next_unloaded_row_for_action(self, action, frame_index, effects_quality="full", *, lookahead_frames=None):
        rows = self.upcoming_rows_for_action(action, frame_index, effects_quality, lookahead_frames=lookahead_frames)
        return rows[0] if rows else None

    def preload_row(self, atlas_id: str, row: int) -> None:
        self._atlas_cache.preload_row(atlas_id, row)

    def needs_async_transition_preload(
        self, from_form: str, to_form: str, effects_quality: str = "full"
    ) -> bool:
        effect = self.form_transition_effect
        if effect is None:
            return False
        if self.needs_async_preload(effect.action, effects_quality):
            return True
        if self.needs_async_preload(self.idle_action_for(from_form), effects_quality):
            return True
        if self.needs_async_preload(self.idle_action_for(to_form), effects_quality):
            return True
        return False

    def preload_transition_atlases(
        self, from_form: str, to_form: str, effects_quality: str = "full"
    ) -> None:
        effect = self.form_transition_effect
        if effect is None:
            return
        self.preload_action_atlases(effect.action, effects_quality)
        self.preload_action_atlases(self.idle_action_for(from_form), effects_quality)
        self.preload_action_atlases(self.idle_action_for(to_form), effects_quality)

    def spec(self, action: ActionKey) -> AnimationSpec:
        definition = self.definition(action)
        if definition.spec is None:
            raise ValueError(f"action {definition.key} has no animation timing")
        return definition.spec

    def definition(self, action: ActionKey) -> PetActionDefinition:
        return self._action_map[action]

    def transformation_for_enter_action(
        self, action: ActionKey
    ) -> PetTransformationDefinition | None:
        return self._transformation_by_enter_action.get(action)

    def clear_frame_cache(self) -> None:
        """Release animation data while keeping the copied icon available."""
        self._atlas_cache.clear()
        with self._frame_cache_lock:
            self._frame_cache_generation += 1
            self._rendered_actions.clear()
            self._rendered_frame_cache.clear()
            self._rendered_frame_pixels = 0
            self._last_streamed_frame = None
            self._prefetched_chunk = None
            self._last_transition_frame = None

    def validate_atlases(self) -> None:
        """Fully check every atlas, including unused atlases, one image at a time."""
        self._atlas_cache.validate()

    def icon_image(self) -> QImage:
        return self._icon_image.copy()

    def action_menu_items(self, form_key: str | None = None) -> tuple[tuple[str, ActionKey], ...]:
        items = []
        for action in self._action_definitions:
            if (
                not action.show_in_menu or action.role is ActionRole.GAZE
                or action.action_id == self._overlay_action or self.is_speaking_action(action.action_id)
            ):
                continue
            if self.has_form_bursts and action.role is ActionRole.BURST_MOVE:
                owners = self.forms_for_action(action.action_id)
                if not owners or (form_key is not None and form_key not in owners):
                    continue
            items.append((action.label, action.action_id))
        return tuple(items)

    def action_menu_details(self) -> dict[ActionKey, str]:
        """Build precise, pet-specific help text from validated action metadata."""
        interaction_total = sum(
            definition.autoplay_weight
            for definition in self._action_definitions
            if definition.role is ActionRole.INTERACTION
            and definition.autoplay_weight > 0
            and not self.is_speaking_action(definition.action_id)
        )
        movement_totals = {
            direction: sum(
                definition.autoplay_weight
                for definition in self._action_definitions
                if definition.role in {ActionRole.MOVE, ActionRole.BURST_MOVE}
                and definition.direction == direction
                and definition.autoplay_weight > 0
            )
            for direction in (-1, 1)
        }
        details: dict[ActionKey, str] = {}
        for definition in self._action_definitions:
            if (
                not definition.show_in_menu or definition.role is ActionRole.GAZE
                or self.is_speaking_action(definition.action_id)
            ):
                continue
            spec = self.spec(definition.action_id)
            timing = _action_timing_text(spec)
            speed_note = (
                "以上时长按“正常”动画速度计算；慢速时长乘 1.25，快速时长乘 0.75。"
            )
            if definition.role is ActionRole.IDLE:
                behavior = (
                    "这是没有手动动作、闲逛或注视任务时使用的基础待机；"
                    "从菜单选择它会立即结束当前手动动作并回到待机。"
                )
            elif definition.role is ActionRole.MOVE:
                direction = "右" if definition.direction > 0 else "左"
                weight = _nominal_weight_text(
                    definition.autoplay_weight,
                    movement_totals[definition.direction],
                    "同方向闲逛动作",
                )
                behavior = (
                    f"这是普通向{direction}移动。自动闲逛时，窗口按慢速 75、正常 120、"
                    "快速 180 像素/秒移动；手动选择时，100% 大小每切换一帧横移 12 像素，"
                    f"大小设置会同比缩放该距离。{weight}。"
                )
            elif definition.role is ActionRole.BURST_MOVE:
                direction = "右" if definition.direction > 0 else "左"
                start_frame = (definition.travel_start_frame or 0) + 1
                end_frame = (
                    definition.travel_end_frame
                    if definition.travel_end_frame is not None
                    else spec.frame_count - 1
                ) + 1
                ratio = definition.travel_distance_ratio or 0.0
                vertical = definition.max_vertical_ratio or 0.0
                weight = _nominal_weight_text(
                    definition.autoplay_weight,
                    movement_totals[definition.direction],
                    "同方向闲逛动作",
                )
                behavior = (
                    f"这是向{direction}遁光，位移集中在第 {start_frame}–{end_frame} 帧。"
                    f"目标横向距离为屏幕可移动宽度的 {ratio * 100:.0f}%；自动闲逛只有距离至少"
                    f" {definition.min_distance} 像素且边缘空间足够时才允许触发，垂直偏移最多为"
                    f"可移动高度的 {vertical * 100:.0f}%。{weight}；单次触发后冷却"
                    f" {_seconds(definition.cooldown_ms)} 秒。"
                )
            else:
                transformation = self.transformation_for_enter_action(definition.action_id)
                weight = _nominal_weight_text(
                    definition.autoplay_weight,
                    interaction_total,
                    "自主小动作",
                )
                if transformation is None or transformation.ramp_duration_ms is None:
                    behavior = weight
                else:
                    resident_total = sum(
                        choice.weight for choice in transformation.resident_actions
                    )
                    resident_text = "、".join(
                        f"{self.definition(choice.action_id).label}约"
                        f"{choice.weight / resident_total * 100:.0f}%"
                        for choice in transformation.resident_actions
                    )
                    ramp_end = transformation.min_duration_ms + transformation.ramp_duration_ms
                    behavior = (
                        f"这是“{transformation.label}”常驻状态的进入动作。坐稳后至少停留"
                        f" {_seconds(transformation.min_duration_ms)} 秒；到"
                        f" {_seconds(ramp_end)} 秒后每个坐姿小动作结束时的退出概率提高到"
                        f" {transformation.exit_chance_after_ramp}%，最迟"
                        f" {_seconds(transformation.max_duration_ms)} 秒强制起身。状态内随机为："
                        f"{resident_text}。再次选择本项可请求自然结束。{weight}"
                    )
                    if transformation.avoid_resident_repeat:
                        behavior += "；不会连续重复同一小动作"
                if definition.cooldown_ms:
                    behavior += (
                        f"；播放一次后至少冷却 {_seconds(definition.cooldown_ms)} 秒，"
                        "冷却期间随机动作不会再次选中它"
                    )
                if definition.autoplay_group:
                    behavior += (
                        f"；属于“{definition.autoplay_group}”特效组，程序会避免同组动作连续出现"
                    )
                if not definition.include_in_showcase:
                    behavior += (
                        "；该动作不参加通用“动作展示”"
                    )
                behavior += "。"
            details[definition.action_id] = f"{timing}。{behavior}{speed_note}"
        return details

    def hotkey_action(self, digit: int) -> ActionKey | None:
        return self.digit_shortcuts.get(digit)

    def digit_shortcut_labels(self) -> tuple[tuple[int, str], ...]:
        """Return the current pet's labels for the supported numbered slots."""
        labels: list[tuple[int, str]] = []
        for digit in (*range(1, 10), 0):
            action = self.hotkey_action(digit)
            if action is ActionId.RANDOM:
                labels.append((digit, "按权重随机"))
            elif action is not None:
                labels.append((digit, self.definition(action).label))
        return tuple(labels)

    def autoplay_actions(self) -> tuple[tuple[ActionKey, int], ...]:
        return tuple(
            (definition.action_id, definition.autoplay_weight)
            for definition in self._action_definitions
            if definition.role is ActionRole.INTERACTION
            and definition.action_id != self._overlay_action
            and definition.autoplay_weight > 0
            and not self.is_speaking_action(definition.action_id)
        )

    def interaction_actions(self) -> tuple[ActionKey, ...]:
        return tuple(
            definition.action_id
            for definition in self._action_definitions
            if definition.role is ActionRole.INTERACTION
            and not self.is_speaking_action(definition.action_id)
        )

    def showcase_actions(self) -> tuple[ActionKey, ...]:
        resident_entries = {
            change.enter_action for change in self.transformations
            if change.ramp_duration_ms is not None
        }
        return tuple(
            definition.action_id
            for definition in self._action_definitions
            if definition.role is ActionRole.INTERACTION
            and definition.action_id != self._overlay_action
            and (definition.show_in_menu or definition.autoplay_weight > 0)
            and definition.include_in_showcase
            and definition.action_id not in resident_entries
            and not self.is_speaking_action(definition.action_id)
        )

    def movement_actions(
        self, direction: int, *, include_burst: bool = True
    ) -> tuple[PetActionDefinition, ...]:
        roles = (
            {ActionRole.MOVE, ActionRole.BURST_MOVE}
            if include_burst
            else {ActionRole.MOVE}
        )
        return tuple(
            definition
            for definition in self._action_definitions
            if definition.role in roles and definition.direction == direction
        )

    def resolve_action(self, requested: ActionKey) -> ActionKey:
        if requested in self._action_map:
            return self._action_map[requested].action_id
        if isinstance(requested, ActionId):
            for digit, command in KEY_TO_ACTION.items():
                if command is requested:
                    action = self.hotkey_action(digit)
                    if action is not None and action is not ActionId.RANDOM:
                        return action
                    break
        raise ValueError(f"unsupported action: {requested}")

    def look_frame(self, degrees: float) -> FrameAsset:
        action = self._form_definition(self.default_form).gaze_action
        index = self._look_index(self.look_degrees, degrees)
        frame = self.rendered_frame(action, index)
        return self._frame_asset(action, index, frame)

    def nearest_look_frame(self, degrees: float) -> FrameAsset:
        """Return the nearest clear gaze keyframe for an arbitrary angle."""
        angles = self.look_degrees
        if (
            not angles
            or not isinstance(degrees, (int, float))
            or isinstance(degrees, bool)
            or not 0.0 <= degrees < 360.0
        ):
            raise ValueError("direction must be between 0 and 360 degrees")
        step = 360.0 / len(angles)
        return self.look_frame(angles[round(degrees / step) % len(angles)])

    def hit_test(self, frame: FrameAsset, x: float, y: float, scale: float) -> bool:
        if scale <= 0 or x < 0 or y < 0:
            return False
        source_x, source_y = int(x / scale), int(y / scale)
        if source_x >= frame.image.width() or source_y >= frame.image.height():
            return False
        return frame.image.pixelColor(source_x, source_y).alpha() > 0

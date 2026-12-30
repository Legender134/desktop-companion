from __future__ import annotations

from collections import Counter, OrderedDict
from collections.abc import Callable, Mapping
from dataclasses import replace
from math import ceil, floor
from threading import Lock
from types import MappingProxyType
from typing import ClassVar

from PySide6.QtCore import QPoint, QRect, QRectF, Qt
from PySide6.QtGui import QImage, QPainter

from ._animation_atlas import (
    AtlasFrameError, _ATLAS_CACHE_PIXELS, _AtlasCache, _AtlasInspection, _frame_angles,
)
from .async_preloader import _RESIDENT_BUDGET_RATIO, _SURFACE_CACHE_BYTES
from ._animation_layers import (
    _LayeredAnimationFrames, _layer_position, _local_frame_index, _scaled_layer_size,
)
from ._pet_pack_files import _MAX_ATLAS_DIMENSION, _MAX_ATLAS_PIXELS
from .constants import KEY_TO_ACTION
from .hit_zones import HitZoneDefinition
from .models import (
    ActionId,
    ActionKey,
    ActionRole,
    AnimationSpec,
    FrameAsset,
    PetActionDefinition,
    PetActionLayerDefinition,
    PetFormDefinition,
    PetTransformationDefinition,
    RenderedFrame,
    VideoAtlasDefinition,
)
from .render_resources import DecodeBudgetExceeded
from .pet_registry import PetDefinition, PetRegistry
from .render_resources import PackRevision, ScopedSurfaceCache, SharedRenderResources
from .resource_locator import resource_root


_RENDERED_ACTION_CACHE_LIMIT = 4
_RENDERED_ACTION_CACHE_PIXELS = 96_000_000
_RENDERED_FRAME_CACHE_LIMIT = 160
_RENDERED_FRAME_CACHE_PIXELS = 160_000_000
_ASYNC_PRELOAD_ATLAS_PIXELS = 16_000_000
_ASYNC_PRELOAD_STRIP_PIXELS = 2_000_000
_RESIDENT_LOOP_BYTES = int(_SURFACE_CACHE_BYTES * _RESIDENT_BUDGET_RATIO)
_NATIVE_SURFACE = object()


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


def _scale_transition_bounds(
    left: int, top: int, right: int, bottom: int, scale: float
) -> tuple[int, int, int, int]:
    return floor(left * scale), floor(top * scale), ceil(right * scale), ceil(bottom * scale)


def _scale_transition_rect(rect: QRect, scale: float) -> QRect:
    if scale == 1.0:
        return rect
    x, y, width, height = rect.getRect()
    left, top, right, bottom = _scale_transition_bounds(x, y, x + width, y + height, scale)
    return QRect(left, top, right - left, bottom - top)


class AnimationCatalog(_LayeredAnimationFrames):
    """Validated frames and semantic actions from a desktop-pet pack."""

    sprite_version: ClassVar[int] = PetDefinition.sprite_version
    pixel_ratio: float = 1.0
    is_hd_pack: bool = False
    pack_tier: str = "standard"

    def __init__(
        self, definition: PetDefinition, *, inspected_atlases: _AtlasInspection | None = None,
        render_resources: SharedRenderResources | None = None, reload_revision: bool = False,
    ):
        if not definition.atlases:
            raise ValueError("pet pack must define at least one atlas")
        first_atlas = definition.atlases[0]
        self.icon_atlas = definition.icon_atlas or first_atlas.key
        self._atlas_cache = _AtlasCache(
            definition, self.icon_atlas, inspected_atlases=inspected_atlases
        )
        self._definition = definition
        self._initial_source_revision = self._atlas_cache.source_revision or PackRevision.from_definition(definition)
        self.pack_revision: PackRevision | None = None
        self._shared_frames: tuple[SharedRenderResources, PackRevision, ScopedSurfaceCache] | None = None
        if render_resources is not None:
            render_resources.bind_catalog(self, reload=reload_revision)
        self._atlas_dimensions = self._atlas_cache.dimensions
        self._atlas_definitions = self._atlas_cache.definitions
        self.has_video = any(atlas.video is not None for atlas in definition.atlases)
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
        self._form_transition_actions = frozenset(
            action for item in self.transformations for action in (item.enter_action, item.exit_action)
        )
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
        self._forms_by_action = definition.collect_action_forms()
        self._auxiliary_actions = definition.auxiliary_action_ids
        self._chat_actions_by_form = definition.chat_actions_by_form()
        self._rendered_actions: OrderedDict[
            tuple[ActionKey, str], tuple[RenderedFrame, ...]
        ] = OrderedDict()
        self._rendered_frame_cache: OrderedDict[
            tuple[ActionKey, str, int], RenderedFrame
        ] = OrderedDict()
        self._rendered_frame_pixels = 0
        self._last_streamed_frame = None
        self._resident_surface_cache: dict[tuple[ActionKey, int, int, int, bool], bool] = {}
        self._row_frames_cache: dict[tuple[ActionKey, str], dict[tuple[str, int], tuple[tuple[int, int, int], ...]]] = {}
        self._transition_idle_cache: OrderedDict[tuple[ActionKey, str, int, int, int, int], tuple[QImage, QImage]] = OrderedDict()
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
        declared_shortcuts = dict(definition.digit_shortcuts)
        self._effective_digits = {
            form.key: MappingProxyType(self._resolve_digit_shortcuts(form, declared_shortcuts))
            for form in self.forms
        }

    @classmethod
    def load_default(cls) -> "AnimationCatalog":
        return cls.load_pet("shiyi")

    @classmethod
    def load_pet(cls, pet_id: str) -> "AnimationCatalog":
        snapshot = PetRegistry(resource_root() / "pets", None).refresh()
        definition = snapshot.by_id(pet_id)
        if definition is None:
            raise ValueError(f"unknown pet: {pet_id}")
        return cls.load_definition(definition, inspected_atlases=snapshot._inspections.get(definition.manifest_path))

    @classmethod
    def load_definition(
        cls, definition: PetDefinition, *, inspected_atlases: _AtlasInspection | None = None,
        render_resources: SharedRenderResources | None = None, reload_revision: bool = False,
    ) -> "AnimationCatalog":
        return cls(
            definition, inspected_atlases=inspected_atlases,
            render_resources=render_resources, reload_revision=reload_revision,
        )

    def source_revision(self, *, refresh: bool = False) -> PackRevision:
        if refresh:
            return self._atlas_cache.refresh_source_revision(self._definition)
        return self._atlas_cache.source_revision or self._initial_source_revision

    def bind_render_resources(self, resources: SharedRenderResources, revision: PackRevision) -> None:
        same_content = revision.overlay_fingerprint == self._initial_source_revision.overlay_fingerprint
        self._atlas_cache.bind_render_resources(resources, revision, seed_initial=same_content)
        current = self._shared_frames
        if current is None or current[:2] != (resources, revision):
            if hasattr(self, "_frame_cache_lock"):
                self.clear_frame_cache()
            self._shared_frames = resources, revision, ScopedSurfaceCache(resources, revision)
        self.pack_revision = revision

    def _native_surfaces(self) -> ScopedSurfaceCache | None:
        if self._shared_frames is None:
            return None
        resources, revision, cache = self._shared_frames
        session = resources.current_session()
        if (session is not None and session.resources is resources and session.revision != revision
                and session.revision.source == revision.source and session.revision.tier == revision.tier):
            return session.surface_cache
        return cache

    @staticmethod
    def _cached_native_frame(cache: ScopedSurfaceCache, key: object) -> RenderedFrame | None:
        result = cache.get_ready(((_NATIVE_SURFACE, key), 0, 0, False))
        return result[0] if result is not None else None

    @staticmethod
    def _store_native_frame(
        cache: ScopedSurfaceCache, key: object, frame: RenderedFrame, epoch: int,
    ) -> None:
        cache.put((_NATIVE_SURFACE, key), 0, 0, frame.image, frame=frame, epoch=epoch)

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
        idle = self.definition(self.idle_action_for(form_key))
        layer = next(layer for layer in idle.layers if layer.hit_test)
        atlas = self._atlas_definitions[layer.atlas_id]
        width, height = _scaled_layer_size(atlas.cell_width, atlas.cell_height, layer.scale_percent)
        pixel_ratio = idle.pixel_ratio or self.pixel_ratio
        if pixel_ratio == 1.0:
            return width, height
        return max(1, round(width / pixel_ratio)), max(1, round(height / pixel_ratio))

    def is_wide_action(self, action: ActionKey) -> bool:
        definition = self._action_map.get(action)
        return bool(definition and definition.wide_canvas and definition.role is ActionRole.INTERACTION
                    and len(definition.layers) == 1)

    def caps_strip_surface(
        self, action: ActionKey, scale_percent: int, screen_dpr: float, *, hardware: bool = False,
    ) -> bool:
        """Share equivalent strip pixels across raster startup and DComp activation."""
        if hardware:
            if self._simple_strip_layer(action, "full") is None:
                return True
        elif not self.is_wide_action(action):
            return False
        definition = self.definition(action)
        atlas = self._atlas_definitions[definition.layers[0].atlas_id]
        w, h = atlas.cell_width, atlas.cell_height
        ratio = definition.pixel_ratio or self.pixel_ratio
        tw, th = self._scaled_physical_size(w, h, ratio, scale_percent, screen_dpr)
        return tw > w or th > h

    def parallel_strip_decode(self, action: ActionKey, atlas_id: str) -> bool:
        if self.pack_tier == "uhd" or self.is_wide_action(action):
            return True
        spec = self.spec(action)
        cols = self._atlas_dimensions[atlas_id][0] // self._atlas_definitions[atlas_id].cell_width
        return spec.cycle_ms * cols < 220 * spec.frame_count

    def needs_strip_prefix(self, action: ActionKey, quality: str) -> bool:
        simple = self._simple_strip_layer(action, quality)
        if simple is None:
            return False
        atlas_id = simple[1].atlas_id
        return self.pack_tier == "uhd" or (
            self._atlas_cache.strip_pixel_size(atlas_id) >= _ASYNC_PRELOAD_STRIP_PIXELS
            and self.parallel_strip_decode(action, atlas_id)
        )

    def actor_rect(self, frame: RenderedFrame, form_key: str | None) -> QRectF | None:
        """Actor footprint on the displayed canvas, in unscaled logical pixels."""
        identity = frame.action_identity
        if len(identity) < 2 or identity[0] != self.pet_id:
            return None
        action = self._action_map.get(identity[1])
        if action is None:
            return None
        ratio = frame.pixel_ratio
        if action.interaction_rect is not None:
            x, y, width, height = action.interaction_rect
            # The rectangle is authored against the union of all layers. The
            # rendered anchor locates the canvas after optional layers are omitted.
            positions = [_layer_position(layer) for layer in action.layers]
            left = min(column for column, _ in positions)
            top = min(row for _, row in positions)
            canvas_w = frame.native_size[0] if frame.native_size else frame.image.width()
            anchor_x = canvas_w - frame.anchor.x() if frame.canonical_x_flipped else frame.anchor.x()
            x += (left + anchor_x) / ratio
            y += (top + frame.anchor.y()) / ratio
            if frame.canonical_x_flipped:
                x = canvas_w / ratio - x - width
            return QRectF(x, y, width, height)
        if not self.is_wide_action(action.action_id):
            return None
        owner = self.form_for_action(action.action_id, form_key) or self.default_form
        idle = self.definition(self.idle_action_for(owner))
        body = next(layer for layer in idle.layers if layer.hit_test)
        atlas = self._atlas_definitions[body.atlas_id]
        x, y = _layer_position(body)
        width, height = _scaled_layer_size(atlas.cell_width, atlas.cell_height, body.scale_percent)
        if frame.canonical_x_flipped != (idle.mirror_of is not None):
            x = -x - width
        idle_ratio = idle.pixel_ratio or self.pixel_ratio
        return QRectF(frame.anchor.x() / ratio + x / idle_ratio,
                      frame.anchor.y() / ratio + y / idle_ratio, width / idle_ratio, height / idle_ratio)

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
        action, index = self.look_pose_for(form_key, degrees)
        return self.rendered_frame(action, index, effects_quality)

    def look_pose_for(self, form_key: str, degrees: float) -> tuple[ActionKey, int]:
        action = self._form_definition(form_key).gaze_action
        if action is None:
            raise ValueError("direction must be a supported gaze step")
        angles = self.look_degrees_for(form_key)
        return action, self._look_index(angles, degrees)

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
        return self._form_definition(form_key).burst_action_for(direction)

    def movement_actions_for(
        self, form_key: str, direction: int, *, include_burst: bool = True
    ) -> tuple[PetActionDefinition, ...]:
        return self._form_definition(form_key).movement_definitions(
            direction, self._action_map, has_form_bursts=self.has_form_bursts, include_burst=include_burst,
        )

    def allows_wander_for(self, form_key: str) -> bool:
        form = self._form_definition(form_key)
        if form.allow_wander is not None:
            return form.allow_wander
        return any(
            self.definition(action).autoplay_weight > 0
            for action in (
                *form.move_actions_for(-1), *form.move_actions_for(1),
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

    def chat_actions_for(self, form_key: str) -> tuple[ActionKey, ...]:
        return self._chat_actions_by_form[form_key]

    def hit_zones_for(self, form_key: str) -> tuple[HitZoneDefinition, ...]:
        zones = self._form_definition(form_key).hit_zones
        return self._definition.hit_zones if zones is None else zones

    def is_form_transition_action(self, action: ActionKey) -> bool:
        return action == self._overlay_action or action in self._form_transition_actions

    def representative_action_for(self, form_key: str) -> ActionKey:
        return self._form_definition(form_key).representative_action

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

    def cached_rendered_frame(
        self, action: ActionKey, index: int, effects_quality: str = "full",
    ) -> RenderedFrame | None:
        """Look up an already composed native pose without opening a file or waiting for a producer."""
        key = action, effects_quality, index
        shared = self._native_surfaces()
        if shared is not None:
            return self._cached_native_frame(shared, key)
        with self._frame_cache_lock:
            sequence = self._rendered_actions.get((action, effects_quality))
            if sequence is not None and 0 <= index < len(sequence):
                return sequence[index]
            if self._last_streamed_frame is not None and self._last_streamed_frame[0] == key:
                return self._last_streamed_frame[1]
            return self._rendered_frame_cache.get(key)

    def _get_rendered_frame(
        self, action: ActionKey, index: int, effects_quality: str, *, retain: bool
    ) -> RenderedFrame:
        self._check_effects_quality(effects_quality)
        if type(index) is not int or not 0 <= index < self.spec(action).frame_count:
            raise IndexError(f"frame {index} is outside action {action}")
        key = (action, effects_quality, index)
        shared = self._native_surfaces()
        if shared is not None:
            frame = self._cached_native_frame(shared, key)
            if frame is not None:
                return frame
            epoch = shared.epoch
            frame = self._compose_frame(action, index, effects_quality)
            if retain:
                self._store_native_frame(shared, key, frame, epoch)
            return frame
        action_key = (action, effects_quality)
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
        if self._shared_frames is not None:
            return tuple(
                self._get_rendered_frame(action, index, effects_quality, retain=False)
                for index in range(self.spec(action).frame_count)
            )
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

    def _transition_action_bounds(
        self, action: ActionKey, index: int, *, scale: float = 1.0
    ) -> tuple[int, int, int, int]:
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
        scaled_bounds = _scale_transition_bounds(left, top, right, bottom, scale)
        if any(abs(bound) > 2**31 - 1 for bound in scaled_bounds):
            raise ValueError(f"formTransitionEffect action {action} exceeds Qt's coordinate range")
        return scaled_bounds

    def _validate_transition_canvases(self) -> None:
        effect = self.form_transition_effect
        if effect is None or len(self.forms) < 2:
            return
        pixel_ratio = self.definition(effect.action).pixel_ratio or self.pixel_ratio
        idle_bounds = set()
        for form in self.forms:
            idle_ratio = self.definition(form.idle_action).pixel_ratio or self.pixel_ratio
            idle_bounds.add(
                self._transition_action_bounds(form.idle_action, 0, scale=pixel_ratio / idle_ratio)
            )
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

    def cached_transition_frame(
        self, from_form: str, to_form: str, index: int, effects_quality: str,
    ) -> RenderedFrame | None:
        identity = self.frame_request_key(self.form_transition_effect.action, index, effects_quality,
                                          overlay=(from_form, to_form))
        shared = self._native_surfaces()
        if shared is not None:
            return self._cached_native_frame(shared, identity)
        with self._frame_cache_lock:
            frame = self._last_transition_frame
            return frame if frame is not None and frame.identity == identity else None

    def _get_transition_frame(
        self, from_form: str, to_form: str, index: int, effects_quality: str, *, retain: bool
    ) -> RenderedFrame:
        effect = self.form_transition_effect
        if effect is None or not 0 <= index < self.spec(effect.action).frame_count:
            raise ValueError("transition frame is outside the configured formTransitionEffect")
        identity = self.frame_request_key(effect.action, index, effects_quality, overlay=(from_form, to_form))
        shared = self._native_surfaces()
        if shared is not None:
            previous = self._cached_native_frame(shared, identity)
            if previous is not None:
                return previous
            epoch = shared.epoch
        else:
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
        # Composite on the effect's native pixel grid, with both images aligned
        # at the world anchor even when the idle uses a different density.
        idle_scale = overlay.pixel_ratio / idle.pixel_ratio
        idle_rect = _scale_transition_rect(QRect(-idle.anchor, idle.image.size()), idle_scale)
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
            if idle_scale != 1.0:
                painter.setRenderHint(QPainter.RenderHint.SmoothPixmapTransform)
            painter.drawImage(idle_rect.translated(-origin), idle.image)
            painter.drawImage(overlay_rect.topLeft() - origin, overlay.image)
        body_rect = _scale_transition_rect(idle.body_rect.translated(-idle.anchor), idle_scale)
        body_image = idle.body_image
        if body_image.size() != body_rect.size():
            body_image = body_image.scaled(
                body_rect.size(), Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        frame = RenderedFrame(
            image, body_image, body_rect.translated(-origin), -origin, identity,
            pixel_ratio=overlay.pixel_ratio,
            canonical_x_flipped=idle.canonical_x_flipped,
        )
        if retain:
            if shared is not None:
                self._store_native_frame(shared, identity, frame, epoch)
            else:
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
        self,
        action: ActionKey,
        index: int,
        effects_quality: str = "full",
        *,
        overlay: tuple[str, str] | None = None,
        scale_percent: int | None = None,
        screen_dpr: float | None = None,
        cap_to_native: bool = False,
    ) -> RenderedFrame:
        """Compose a frame for the sized surface cache without duplicating native cache entries.

        When *scale_percent* and *screen_dpr* are supplied for a simple single-layer
        action, crop and scale directly from the cached atlas strip via a zero-copy
        strided view so no native-resolution cell copy is allocated.
        """
        if overlay is not None:
            return self._get_transition_frame(*overlay, index, effects_quality, retain=False)
        if scale_percent is not None and screen_dpr is not None:
            self._check_effects_quality(effects_quality)
            definition = self._action_map[action]
            if len(definition.layers) == 1 and 0 <= index < self.spec(action).frame_count:
                layer = definition.layers[0]
                local_index = _local_frame_index(layer, index)
                if (
                    local_index is not None
                    and layer.hit_test
                    and layer.opacity_percent == 100
                    and layer.scale_percent == 100
                    and not (effects_quality == "simplified" and layer.optional_in_simplified)
                ):
                    atlas = self._atlas_definitions[layer.atlas_id]
                    cw, ch = atlas.cell_width, atlas.cell_height
                    pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
                    phys_w, phys_h = self._scaled_physical_size(
                        cw, ch, pixel_ratio, scale_percent, screen_dpr,
                        cap_to_native=cap_to_native or self.is_wide_action(action),
                    )
                    if phys_w * phys_h * 4 <= _SURFACE_CACHE_BYTES:
                        row, col = self._cell_coordinates(layer, local_index)
                        canonical_x_flipped = definition.mirror_of is not None
                        surface = self._atlas_cache.read_cell_scaled(
                            layer.atlas_id,
                            row,
                            col,
                            phys_w,
                            phys_h,
                            mirror=canonical_x_flipped,
                            transient=self.is_wide_action(action),
                        )
                        if surface.devicePixelRatio() != screen_dpr:
                            surface.setDevicePixelRatio(screen_dpr)
                        pos_x, pos_y = _layer_position(layer)
                        anchor = QPoint(-pos_x, -pos_y)
                        if canonical_x_flipped:
                            anchor = QPoint(cw - anchor.x(), anchor.y())
                        identity = (
                            self.pet_id,
                            action,
                            effects_quality,
                            index,
                            ((layer.atlas_id, local_index),),
                        )
                        return RenderedFrame(
                            surface,
                            surface,
                            QRect(0, 0, cw, ch),
                            anchor,
                            identity,
                            pixel_ratio=pixel_ratio,
                            native_size=(cw, ch),
                            canonical_x_flipped=canonical_x_flipped,
                        )
        return self._get_rendered_frame(action, index, effects_quality, retain=False)

    def video_cell(self, action: ActionKey, index: int) -> tuple[VideoAtlasDefinition, int] | None:
        """The MP4 follows WebP cells in row-major order, including frameMap and mirrorOf."""
        definition = self._action_map.get(action)
        if not self.has_video or definition is None or len(definition.layers) != 1:
            return None
        layer = definition.layers[0]
        atlas = self._atlas_definitions[layer.atlas_id]
        if (atlas.video is None or not layer.hit_test or not layer.opacity_percent
                or not 0 <= index < self.spec(action).frame_count):
            return None
        local = _local_frame_index(layer, index)
        if local is None:
            return None
        row, column = self._cell_coordinates(layer, local)
        cell = row * (self._atlas_dimensions[layer.atlas_id][0] // atlas.cell_width) + column
        return (atlas.video, cell) if cell < atlas.video.frame_count else None

    def video_source_resident(self, action: ActionKey, index: int) -> bool:
        """Whether this single-layer video pose has a decoded WebP source."""
        source = self.video_cell(action, index)
        if source is None:
            return False
        atlas_id = self._action_map[action].layers[0].atlas_id
        cols = self._atlas_dimensions[atlas_id][0] // self._atlas_definitions[atlas_id].cell_width
        return self._atlas_cache.is_cell_resident(atlas_id, source[1] // cols)

    def _simple_strip_layer(
        self, action: ActionKey, effects_quality: str
    ) -> tuple[PetActionDefinition, PetActionLayerDefinition] | None:
        definition = self._action_map.get(action)
        if definition is None or len(definition.layers) != 1:
            return None
        layer = definition.layers[0]
        if (
            not layer.hit_test
            or layer.opacity_percent != 100
            or layer.scale_percent != 100
            or (effects_quality == "simplified" and layer.optional_in_simplified)
            or not self._atlas_cache.has_row_strips(layer.atlas_id)
        ):
            return None
        return definition, layer

    def _row_frame_map(
        self, action: ActionKey, effects_quality: str
    ) -> dict[tuple[str, int], tuple[tuple[int, int, int], ...]]:
        cache_key = (action, effects_quality)
        with self._frame_cache_lock:
            cached = self._row_frames_cache.get(cache_key)
        if cached is not None:
            return cached
        simple = self._simple_strip_layer(action, effects_quality)
        if simple is None:
            with self._frame_cache_lock:
                self._row_frames_cache[cache_key] = {}
            return {}
        definition, layer = simple
        spec = self.spec(action)
        rows: dict[tuple[str, int], list[tuple[int, int, int]]] = {}
        for idx in range(spec.frame_count):
            local_index = _local_frame_index(layer, idx)
            if local_index is None:
                continue
            row, col = self._cell_coordinates(layer, local_index)
            rows.setdefault((layer.atlas_id, row), []).append((idx, local_index, col))
        result = {k: tuple(v) for k, v in rows.items()}
        with self._frame_cache_lock:
            self._row_frames_cache[cache_key] = result
        return result

    @staticmethod
    def _scaled_physical_size(
        cw: int,
        ch: int,
        pixel_ratio: float,
        scale_percent: int,
        screen_dpr: float,
        *,
        cap_to_native: bool = False,
    ) -> tuple[int, int]:
        logical_scale = (scale_percent / 100.0) / max(1.0, float(pixel_ratio))
        phys_w = max(1, floor(max(1, round(cw * logical_scale)) * screen_dpr + 0.5))
        phys_h = max(1, floor(max(1, round(ch * logical_scale)) * screen_dpr + 0.5))
        if cap_to_native:
            phys_w = min(phys_w, max(1, cw))
            phys_h = min(phys_h, max(1, ch))
        return phys_w, phys_h

    def _strip_cell_key(
        self, definition: PetActionDefinition, layer: PetActionLayerDefinition, index: int
    ) -> tuple[object, ...] | None:
        local_index = _local_frame_index(layer, index)
        if local_index is None:
            return None
        row, col = self._cell_coordinates(layer, local_index)
        pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        return self.pet_id, "cell", layer.atlas_id, row, col, round(pixel_ratio * 1000)

    def strip_surface_key(
        self, action: ActionKey, index: int, effects_quality: str = "full"
    ) -> tuple[object, ...] | None:
        """Return canonical unmirrored SurfaceCache key shared across mirrorOf pairs."""
        simple = self._simple_strip_layer(action, effects_quality)
        if simple is None or not 0 <= index < self.spec(action).frame_count:
            return None
        return self._strip_cell_key(*simple, index)

    def make_strip_rendered_frame(
        self, action: ActionKey, index: int, effects_quality: str, surface: QImage
    ) -> RenderedFrame:
        """Wrap a canonical cell or a GPU-only pose with its identity, anchor and mirror flag."""
        definition = self._action_map[action]
        layer = definition.layers[0]
        atlas = self._atlas_definitions[layer.atlas_id]
        cw, ch = _scaled_layer_size(atlas.cell_width, atlas.cell_height, layer.scale_percent)
        pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        local_index = _local_frame_index(layer, index)
        pos_x, pos_y = _layer_position(layer)
        anchor = QPoint(-pos_x, -pos_y)
        mirrored = definition.mirror_of is not None
        if mirrored:
            anchor = QPoint(cw - anchor.x(), anchor.y())
        identity = (
            self.pet_id,
            action,
            effects_quality,
            index,
            ((layer.atlas_id, local_index),),
        )
        return RenderedFrame(
            surface,
            surface,
            QRect(0, 0, cw, ch),
            anchor,
            identity,
            pixel_ratio=pixel_ratio,
            native_size=(cw, ch),
            mirrored=mirrored,
            canonical_x_flipped=mirrored,
        )

    def strip_decode_bytes(self, atlas_id: str, row: int | None = None, *, scaled: bool = False) -> int:
        return self._atlas_cache.strip_decode_bytes(atlas_id, row, scaled=scaled)

    def strip_surface_bytes(
        self,
        action: ActionKey,
        scale_percent: int,
        screen_dpr: float,
        effects_quality: str = "full",
        *,
        cap_to_native: bool = False,
    ) -> int:
        simple = self._simple_strip_layer(action, effects_quality)
        if simple is None:
            return 0
        definition, layer = simple
        atlas = self._atlas_definitions[layer.atlas_id]
        cw, ch = atlas.cell_width, atlas.cell_height
        cols = max(1, self._atlas_dimensions[layer.atlas_id][0] // cw)
        pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        phys_w, phys_h = self._scaled_physical_size(
            cw, ch, pixel_ratio, scale_percent, screen_dpr, cap_to_native=cap_to_native or self.is_wide_action(action)
        )
        return max(1, phys_w * phys_h * 4 * cols)

    def row_frame_identities(
        self,
        action: ActionKey,
        atlas_id: str,
        row: int,
        effects_quality: str = "full",
        *,
        canonical: bool = False,
        overlay: tuple[str, str] | None = None,
    ) -> tuple[object, ...]:
        if overlay is not None:
            effect = self.form_transition_effect
            if effect is None:
                return ()
            entries = self._row_frame_map(effect.action, effects_quality).get((atlas_id, row), ())
            return tuple(
                self.frame_request_key(effect.action, fidx, effects_quality, overlay=overlay)
                for fidx, _, _ in entries
            )
        simple = self._simple_strip_layer(action, effects_quality)
        if simple is None:
            return ()
        entries = self._row_frame_map(action, effects_quality).get((atlas_id, row), ())
        if canonical:
            # The row map has already resolved frame maps and atlas offsets.
            definition, layer = simple
            ratio = round(max(1.0, float(definition.pixel_ratio or self.pixel_ratio)) * 1000)
            return tuple((self.pet_id, "cell", layer.atlas_id, row, col, ratio) for _, _, col in entries)
        return tuple(
            (self.pet_id, action, effects_quality, fidx, ((atlas_id, lidx),))
            for fidx, lidx, _ in entries
        )

    def opening_strip_cells(
        self, action: ActionKey, effects_quality: str, *, row_count: int = 4,
    ) -> dict[tuple[str, int], tuple[tuple[object, ...], ...]]:
        """Group the opening prefix's valid authored poses by source row."""
        simple = self._simple_strip_layer(action, effects_quality)
        if simple is None:
            return {}
        definition, layer = simple
        atlas = self._atlas_definitions[layer.atlas_id]
        columns = self._atlas_dimensions[layer.atlas_id][0] // atlas.cell_width
        limit = max(1, row_count) * columns
        rows: dict[tuple[str, int], list[tuple[object, ...]]] = {}
        for index in range(self.spec(action).frame_count):
            key = self._strip_cell_key(definition, layer, index)
            if key is None:
                continue
            rows.setdefault((key[2], key[3]), []).append(key)
            limit -= 1
            if limit == 0:
                break
        return {row: tuple(dict.fromkeys(keys)) for row, keys in rows.items()}

    def upcoming_strip_batch_plans(
        self,
        action: ActionKey,
        frame_index: int,
        scale_percent: int,
        screen_dpr: float,
        effects_quality: str = "full",
        *,
        loop: bool | None = None,
        is_cached: Callable[[object], bool] | None = None,
        available_stream_bytes: int | None = None,
        inflight_bytes: int = 0,
        cap_to_native: bool = False,
        use_canonical_key: bool = False,
        horizon_out: list[tuple[str, int]] | None = None,
        horizon_rows: int | None = None,
        are_cached: Callable[[tuple[object, ...]], bool] | None = None,
    ) -> tuple[tuple[str, int, int], ...]:
        """Return upcoming (atlas_id, row, start_col) strip plans within a bounded total row horizon."""
        simple = self._simple_strip_layer(action, effects_quality)
        if simple is None:
            return ()
        definition, layer = simple
        spec = self.spec(action)
        if spec.frame_count <= 1 and horizon_rows is None:
            return ()
        atlas = self._atlas_definitions[layer.atlas_id]
        cw, ch = atlas.cell_width, atlas.cell_height
        cols = max(1, self._atlas_dimensions[layer.atlas_id][0] // cw)
        pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        phys_w, phys_h = self._scaled_physical_size(
            cw, ch, pixel_ratio, scale_percent, screen_dpr, cap_to_native=cap_to_native or self.is_wide_action(action)
        )
        strip_surface_bytes = max(1, phys_w * phys_h * 4 * cols)
        avail = _SURFACE_CACHE_BYTES if available_stream_bytes is None else max(1, available_stream_bytes)
        fit = avail // strip_surface_bytes
        if horizon_rows is not None:
            horizon_strips = max(1, min(8, horizon_rows, fit))
        elif fit >= 5:
            horizon_strips = min(6, fit)
        elif fit >= 2:
            horizon_strips = max(2, fit - 1)
        else:
            horizon_strips = 1
        del inflight_bytes  # row_unplayed already bounds total cached+in-flight+uncached rows to horizon_strips
        lookahead_frames = min(64, max(cols * horizon_strips, round(1200 * spec.frame_count / max(1, spec.cycle_ms))))
        if horizon_rows is not None:
            lookahead_frames = spec.frame_count - 1
        if loop is None:
            loop = spec.loops != 1 or self.is_speaking_action(action)
        end = frame_index + 1 + min(lookahead_frames, spec.frame_count - 1)
        indices = (i % spec.frame_count for i in range(frame_index, end if loop else min(end, spec.frame_count)))
        # Group only unplayed frames in playback order per (atlas_id, row) and bound TOTAL horizon rows
        # (counting both cached and uncached rows) so lookahead never wraps around and evicts playhead rows.
        row_unplayed: OrderedDict[tuple[str, int], list[tuple[int, int, int]]] = OrderedDict()
        for idx in indices:
            local_idx = _local_frame_index(layer, idx)
            if local_idx is None:
                continue
            row, col = self._cell_coordinates(layer, local_idx)
            key = (layer.atlas_id, row)
            if key not in row_unplayed:
                if len(row_unplayed) >= horizon_strips:
                    break
                row_unplayed[key] = []
            row_unplayed[key].append((idx, local_idx, col))
        if not row_unplayed:
            return ()
        if horizon_out is not None:
            horizon_out.extend(row_unplayed.keys())
        if use_canonical_key and is_cached is not None and are_cached is not None:
            # A warm loop usually has every cell. Probe it under one cache lock.
            # On a miss the single-cell check below also accounts for terminal errors.
            ratio = round(pixel_ratio * 1000)
            cells = tuple(
                (self.pet_id, "cell", atlas_id, row, col, ratio)
                for (atlas_id, row), poses in row_unplayed.items() for _, _, col in poses
            )
            if are_cached(cells):
                return ()
        upcoming: list[tuple[str, int, int]] = []
        for key, unplayed in row_unplayed.items():
            first_uncached_col: int | None = None
            if is_cached is None:
                first_uncached_col = unplayed[0][2]
            else:
                for fidx, lidx, col in unplayed:
                    ident = (
                        self._strip_cell_key(definition, layer, fidx)
                        if use_canonical_key
                        else (self.pet_id, action, effects_quality, fidx, ((layer.atlas_id, lidx),))
                    )
                    if not is_cached(ident):
                        first_uncached_col = col
                        break
            if first_uncached_col is None:
                continue
            upcoming.append((key[0], key[1], first_uncached_col))
        return tuple(upcoming)

    def upcoming_strip_batches(
        self,
        action: ActionKey,
        frame_index: int,
        scale_percent: int,
        screen_dpr: float,
        effects_quality: str = "full",
        *,
        loop: bool | None = None,
        is_cached: Callable[[object], bool] | None = None,
        available_stream_bytes: int | None = None,
        inflight_bytes: int = 0,
        cap_to_native: bool = False,
        use_canonical_key: bool = False,
    ) -> tuple[tuple[str, int], ...]:
        """Return upcoming (atlas_id, row) strips that have uncached unplayed frames."""
        plans = self.upcoming_strip_batch_plans(
            action,
            frame_index,
            scale_percent,
            screen_dpr,
            effects_quality,
            loop=loop,
            is_cached=is_cached,
            available_stream_bytes=available_stream_bytes,
            inflight_bytes=inflight_bytes,
            cap_to_native=cap_to_native,
            use_canonical_key=use_canonical_key,
        )
        return tuple((aid, row) for aid, row, _ in plans)

    @staticmethod
    def _order_row_entries(
        entries: tuple[tuple[int, int, int], ...], start_col: int
    ) -> tuple[tuple[int, int, int], ...]:
        if len(entries) <= 1:
            return entries
        pivot = next((i for i, (_, _, col) in enumerate(entries) if col == start_col), 0)
        if pivot == 0:
            return entries
        return entries[pivot:] + entries[:pivot]

    def decode_strip_batch(
        self,
        action: ActionKey,
        atlas_id: str,
        row: int,
        scale_percent: int,
        screen_dpr: float,
        effects_quality: str = "full",
        *,
        is_current: Callable[[], bool] | None = None,
        start_col: int = 0,
        cap_to_native: bool = False,
        on_frame: Callable[[object, RenderedFrame, QImage], bool] | None = None,
        use_canonical_mirror: bool = False,
        on_decoded: Callable[[], None] | None = None,
        is_cell_useful: Callable[[int, object], bool] | None = None,
        contains_ready_key: Callable[[object], bool] | None = None,
    ) -> list[tuple[object, RenderedFrame, QImage]]:
        """Decode one row strip transiently and stream-scale its frames for SurfaceCache."""
        simple = self._simple_strip_layer(action, effects_quality)
        if simple is None:
            return []
        definition, layer = simple
        if layer.atlas_id != atlas_id:
            return []
        entries = self._row_frame_map(action, effects_quality).get((atlas_id, row), ())
        if not entries:
            return []
        atlas = self._atlas_definitions[atlas_id]
        cw, ch = atlas.cell_width, atlas.cell_height
        pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        phys_w, phys_h = self._scaled_physical_size(
            cw, ch, pixel_ratio, scale_percent, screen_dpr, cap_to_native=cap_to_native or self.is_wide_action(action)
        )
        if phys_w * phys_h * 4 > _SURFACE_CACHE_BYTES:
            raise DecodeBudgetExceeded(
                f"Display surface {phys_w} x {phys_h} for {action} exceeds the render budget"
            )
        if is_current is not None and not is_current():
            return []
        if contains_ready_key is not None and all(
            contains_ready_key(key) for key in self.row_frame_identities(
                action, atlas_id, row, effects_quality, canonical=use_canonical_mirror,
            )
        ):
            return []
        strip = (self._atlas_cache.decode_strip_transient(atlas_id, row) if (cw, ch) == (phys_w, phys_h)
                 else self._atlas_cache.decode_for_scaling(atlas_id, row))
        if on_decoded is not None:
            on_decoded()
        if is_current is not None and not is_current():
            return []
        pos_x, pos_y = _layer_position(layer)
        anchor = QPoint(-pos_x, -pos_y)
        mirrored_action = definition.mirror_of is not None
        if mirrored_action:
            anchor = QPoint(cw - anchor.x(), anchor.y())
        scale_mirror = mirrored_action and not use_canonical_mirror
        ordered = self._order_row_entries(entries, start_col)
        results: list[tuple[object, RenderedFrame, QImage]] = []
        for fidx, lidx, col in ordered:
            if is_current is not None and not is_current():
                break
            identity = self.pet_id, action, effects_quality, fidx, ((atlas_id, lidx),)
            pub_key = self._strip_cell_key(definition, layer, fidx) if use_canonical_mirror else identity
            if is_cell_useful is not None and not is_cell_useful(fidx, pub_key):
                continue
            if contains_ready_key is not None and contains_ready_key(pub_key):
                continue
            surface = self._atlas_cache.scale_strip_cell(
                strip, atlas, 0, col, phys_w, phys_h, mirror=scale_mirror
            )
            if surface.devicePixelRatio() != screen_dpr:
                surface.setDevicePixelRatio(screen_dpr)
            # Canonical ("cell", ...) entries always store unmirrored surface + mask;
            # callers wrap them via make_strip_rendered_frame() and flip on demand.
            compact = RenderedFrame(
                surface,
                surface,
                QRect(0, 0, cw, ch),
                anchor,
                identity,
                pixel_ratio=pixel_ratio,
                native_size=(cw, ch),
                mirrored=False,
                canonical_x_flipped=scale_mirror,
            )
            if on_frame is not None:
                if not on_frame(pub_key, compact, surface):
                    break
            else:
                results.append((pub_key, compact, surface))
        return results

    def can_batch_transition(self, effects_quality: str = "full") -> bool:
        effect = self.form_transition_effect
        return (
            effect is not None
            and self._simple_strip_layer(effect.action, effects_quality) is not None
        )

    def _transition_idle_geometry(
        self, form: str, effects_quality: str
    ) -> tuple[ActionKey, QRect, QPoint, QRect, float]:
        effect = self.form_transition_effect
        assert effect is not None
        idle_action = self.idle_action_for(form)
        idle_def = self.definition(idle_action)
        idle_ratio = max(1.0, float(idle_def.pixel_ratio or self.pixel_ratio))
        simple = self._simple_strip_layer(idle_action, effects_quality)
        if simple is not None:
            _, layer = simple
            atlas = self._atlas_definitions[layer.atlas_id]
            cw, ch = atlas.cell_width, atlas.cell_height
            pos_x, pos_y = _layer_position(layer)
            anchor = QPoint(-pos_x, -pos_y)
            if idle_def.mirror_of is not None:
                anchor = QPoint(cw - anchor.x(), anchor.y())
            return idle_action, QRect(0, 0, cw, ch), anchor, QRect(0, 0, cw, ch), idle_ratio
        idle = self._get_rendered_frame(idle_action, 0, effects_quality, retain=False)
        return idle_action, idle.image.rect(), idle.anchor, idle.body_rect, idle.pixel_ratio

    def _transition_scaled_idle(
        self,
        form: str,
        effects_quality: str,
        target_w: int,
        target_h: int,
        body_w: int,
        body_h: int,
    ) -> tuple[QImage, QImage]:
        idle_action = self.idle_action_for(form)
        idle_mirrored = self.definition(idle_action).mirror_of is not None
        cache_key = (idle_action, effects_quality, target_w, target_h, body_w, body_h)
        shared = self._native_surfaces()
        if shared is not None:
            prepared = self._cached_native_frame(shared, cache_key)
            if prepared is not None:
                return prepared.image, prepared.body_image
            epoch = shared.epoch
        else:
            with self._frame_cache_lock:
                cached = self._transition_idle_cache.get(cache_key)
                if cached is not None:
                    self._transition_idle_cache.move_to_end(cache_key)
                    return cached

        def remember(image: QImage, body: QImage) -> tuple[QImage, QImage]:
            if shared is not None:
                prepared = RenderedFrame(
                    image, body, body.rect(), QPoint(), cache_key, canonical_x_flipped=idle_mirrored,
                )
                self._store_native_frame(shared, cache_key, prepared, epoch)
            else:
                with self._frame_cache_lock:
                    self._transition_idle_cache[cache_key] = image, body
                    if len(self._transition_idle_cache) > 16:
                        self._transition_idle_cache.popitem(last=False)
            return image, body

        simple = self._simple_strip_layer(idle_action, effects_quality)
        if simple is not None:
            _, layer = simple
            local_idx = _local_frame_index(layer, 0)
            if local_idx is not None:
                row, col = self._cell_coordinates(layer, local_idx)
                atlas = self._atlas_definitions[layer.atlas_id]
                strip = self._atlas_cache.decode_strip_transient(layer.atlas_id, row)
                scaled_idle = self._atlas_cache.scale_strip_cell(
                    strip,
                    atlas,
                    0,
                    col,
                    target_w,
                    target_h,
                    mirror=idle_mirrored,
                )
                scaled_body = (
                    scaled_idle
                    if (body_w, body_h) == (target_w, target_h)
                    else scaled_idle.scaled(
                        body_w,
                        body_h,
                        Qt.AspectRatioMode.IgnoreAspectRatio,
                        Qt.TransformationMode.FastTransformation,
                    )
                )
                return remember(scaled_idle, scaled_body)
        idle = self._get_rendered_frame(idle_action, 0, effects_quality, retain=False)
        scaled_idle = (
            idle.image
            if (idle.image.width(), idle.image.height()) == (target_w, target_h)
            else idle.image.scaled(
                target_w,
                target_h,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        )
        scaled_body = (
            idle.body_image
            if (idle.body_image.width(), idle.body_image.height()) == (body_w, body_h)
            else idle.body_image.scaled(
                body_w,
                body_h,
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.FastTransformation,
            )
        )
        return remember(scaled_idle, scaled_body)

    def upcoming_transition_batch_plans(
        self,
        from_form: str,
        to_form: str,
        frame_index: int,
        scale_percent: int,
        screen_dpr: float,
        effects_quality: str = "full",
        *,
        is_cached: Callable[[object], bool] | None = None,
        available_stream_bytes: int | None = None,
        inflight_bytes: int = 0,
        cap_to_native: bool = False,
        horizon_out: list[tuple[str, int]] | None = None,
    ) -> tuple[tuple[str, int, int], ...]:
        """Return upcoming (atlas_id, row, start_col) plans within a bounded total row horizon."""
        effect = self.form_transition_effect
        if effect is None:
            return ()
        simple = self._simple_strip_layer(effect.action, effects_quality)
        if simple is None:
            return ()
        definition, layer = simple
        spec = self.spec(effect.action)
        if spec.frame_count <= 1:
            return ()
        atlas = self._atlas_definitions[layer.atlas_id]
        cw, ch = atlas.cell_width, atlas.cell_height
        cols = max(1, self._atlas_dimensions[layer.atlas_id][0] // cw)
        pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        phys_w, phys_h = self._scaled_physical_size(
            cw, ch, pixel_ratio, scale_percent, screen_dpr, cap_to_native=cap_to_native
        )
        strip_surface_bytes = max(1, phys_w * phys_h * 4 * cols)
        avail = _SURFACE_CACHE_BYTES if available_stream_bytes is None else max(1, available_stream_bytes)
        fit = avail // strip_surface_bytes
        horizon_strips = min(6, fit) if fit >= 5 else max(1, min(6, fit - 1))
        del inflight_bytes  # row_unplayed already bounds total cached+in-flight+uncached rows to horizon_strips
        lookahead_frames = min(64, max(cols * horizon_strips, round(1200 * spec.frame_count / max(1, spec.cycle_ms))))
        indices = (
            frame_index,
            *self.upcoming_frame_indices(effect.action, frame_index, loop=False, lookahead_frames=lookahead_frames),
        )
        row_unplayed: OrderedDict[tuple[str, int], list[tuple[int, int]]] = OrderedDict()
        for idx in indices:
            local_idx = _local_frame_index(layer, idx)
            if local_idx is None:
                continue
            row, col = self._cell_coordinates(layer, local_idx)
            key = (layer.atlas_id, row)
            if key not in row_unplayed:
                if len(row_unplayed) >= horizon_strips:
                    break
                row_unplayed[key] = []
            row_unplayed[key].append((idx, col))
        if not row_unplayed:
            return ()
        if horizon_out is not None:
            horizon_out.extend(row_unplayed.keys())
        overlay_pair = (from_form, to_form)
        upcoming: list[tuple[str, int, int]] = []
        for key, unplayed in row_unplayed.items():
            first_uncached_col: int | None = None
            if is_cached is None:
                first_uncached_col = unplayed[0][1]
            else:
                for fidx, col in unplayed:
                    ident = self.frame_request_key(effect.action, fidx, effects_quality, overlay=overlay_pair)
                    if not is_cached(ident):
                        first_uncached_col = col
                        break
            if first_uncached_col is None:
                continue
            upcoming.append((key[0], key[1], first_uncached_col))
        return tuple(upcoming)

    def decode_transition_strip_batch(
        self,
        from_form: str,
        to_form: str,
        atlas_id: str,
        row: int,
        scale_percent: int,
        screen_dpr: float,
        effects_quality: str = "full",
        *,
        is_current: Callable[[], bool] | None = None,
        start_col: int = 0,
        cap_to_native: bool = False,
        on_frame: Callable[[object, RenderedFrame, QImage], bool] | None = None,
        on_decoded: Callable[[], None] | None = None,
    ) -> list[tuple[object, RenderedFrame, QImage]]:
        """Decode an overlay strip transiently and composite onto pre-scaled idle at display size."""
        effect = self.form_transition_effect
        if effect is None:
            return []
        simple = self._simple_strip_layer(effect.action, effects_quality)
        if simple is None:
            return []
        definition, layer = simple
        if layer.atlas_id != atlas_id:
            return []
        entries = self._row_frame_map(effect.action, effects_quality).get((atlas_id, row), ())
        if not entries:
            return []
        atlas = self._atlas_definitions[atlas_id]
        cw, ch = atlas.cell_width, atlas.cell_height
        overlay_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        pos_x, pos_y = _layer_position(layer)
        ov_anchor = QPoint(-pos_x, -pos_y)
        ov_mirror = definition.mirror_of is not None
        if ov_mirror:
            ov_anchor = QPoint(cw - ov_anchor.x(), ov_anchor.y())
        overlay_rect = QRect(-ov_anchor, QRect(0, 0, cw, ch).size())

        strip = self._atlas_cache.decode_strip_transient(atlas_id, row)
        if on_decoded is not None:
            on_decoded()
        if is_current is not None and not is_current():
            return []

        ordered = self._order_row_entries(entries, start_col)
        geom_cache: dict[str, tuple[QRect, QRect, QPoint, QRect, int, int, QRect, bool, QImage, QImage]] = {}
        overlay_pair = (from_form, to_form)
        results: list[tuple[object, RenderedFrame, QImage]] = []
        for fidx, _, col in ordered:
            if is_current is not None and not is_current():
                break
            form = from_form if fidx < effect.swap_frame else to_form
            cached_geom = geom_cache.get(form)
            if cached_geom is None:
                idle_action, idle_img_rect, idle_anchor, idle_body_rect, idle_ratio = self._transition_idle_geometry(
                    form, effects_quality
                )
                idle_scale = overlay_ratio / idle_ratio
                idle_rect = _scale_transition_rect(QRect(-idle_anchor, idle_img_rect.size()), idle_scale)
                bounds = idle_rect.united(overlay_rect)
                origin = bounds.topLeft()
                body_rect = _scale_transition_rect(idle_body_rect.translated(-idle_anchor), idle_scale)
                phys_w, phys_h = self._scaled_physical_size(
                    bounds.width(),
                    bounds.height(),
                    overlay_ratio,
                    scale_percent,
                    screen_dpr,
                    cap_to_native=cap_to_native,
                )
                if phys_w * phys_h * 4 > _SURFACE_CACHE_BYTES:
                    continue
                sx = phys_w / max(1, bounds.width())
                sy = phys_h / max(1, bounds.height())
                idle_rel = idle_rect.translated(-origin)
                ov_rel = overlay_rect.translated(-origin)
                idle_dst = QRect(
                    round(idle_rel.x() * sx),
                    round(idle_rel.y() * sy),
                    max(1, round(idle_rel.width() * sx)),
                    max(1, round(idle_rel.height() * sy)),
                )
                ov_dst = QRect(
                    round(ov_rel.x() * sx),
                    round(ov_rel.y() * sy),
                    max(1, round(ov_rel.width() * sx)),
                    max(1, round(ov_rel.height() * sy)),
                )
                body_w = max(1, round(body_rect.width() * sx))
                body_h = max(1, round(body_rect.height() * sy))
                idle_img, body_img = self._transition_scaled_idle(
                    form, effects_quality, idle_dst.width(), idle_dst.height(), body_w, body_h
                )
                cached_geom = (
                    bounds,
                    body_rect,
                    origin,
                    idle_dst,
                    phys_w,
                    phys_h,
                    ov_dst,
                    self.definition(idle_action).mirror_of is not None,
                    idle_img,
                    body_img,
                )
                geom_cache[form] = cached_geom

            bounds, body_rect, origin, idle_dst, phys_w, phys_h, ov_dst, idle_mirrored, idle_img, body_img = cached_geom
            ov_scaled = self._atlas_cache.scale_strip_cell(
                strip, atlas, 0, col, ov_dst.width(), ov_dst.height(), mirror=ov_mirror
            )
            surface = QImage(phys_w, phys_h, QImage.Format.Format_ARGB32_Premultiplied)
            if surface.isNull():
                raise AtlasFrameError(atlas_id, ValueError("could not allocate display formTransitionEffect canvas"))
            surface.fill(Qt.GlobalColor.transparent)
            with QPainter(surface) as painter:
                painter.drawImage(idle_dst.topLeft(), idle_img)
                painter.drawImage(ov_dst.topLeft(), ov_scaled)
            if surface.devicePixelRatio() != screen_dpr:
                surface.setDevicePixelRatio(screen_dpr)
            identity = self.frame_request_key(effect.action, fidx, effects_quality, overlay=overlay_pair)
            compact = RenderedFrame(
                surface,
                body_img,
                body_rect.translated(-origin),
                -origin,
                identity,
                pixel_ratio=overlay_ratio,
                native_size=(bounds.width(), bounds.height()),
                canonical_x_flipped=idle_mirrored,
            )
            if on_frame is not None:
                if not on_frame(identity, compact, surface):
                    break
            else:
                results.append((identity, compact, surface))
        return results

    def rehydrate_strip_frame(self, frame: RenderedFrame) -> RenderedFrame | None:
        """Restore native unmirrored pixels for the renderer to flip at presentation."""
        identity = frame.identity
        if not isinstance(identity, tuple) or len(identity) != 5 or identity[0] != self.pet_id:
            return None
        _, action, quality, index, _ = identity
        if not isinstance(action, str) or not isinstance(quality, str) or not isinstance(index, int):
            return None
        key = self.strip_surface_key(action, index, quality)
        if key is None:
            return None
        _, _, atlas_id, row, col, _ = key
        image = self._atlas_cache.cell(atlas_id, row, col)
        return self.make_strip_rendered_frame(action, index, quality, image)

    def rehydrate_frame(self, frame: RenderedFrame) -> RenderedFrame:
        """Rebuild the native-resolution RenderedFrame for a compacted surface frame."""
        ident = frame.identity
        if isinstance(ident, tuple) and len(ident) == 2 and ident[0] == "form-cleanup" and isinstance(ident[1], tuple):
            inner = self.rehydrate_frame(replace(frame, identity=ident[1]))
            return inner.body_only() if inner is not frame else frame
        if not isinstance(ident, tuple) or len(ident) < 4 or ident[0] != self.pet_id:
            return frame
        if ident[1] == "formTransitionEffect" and len(ident) >= 7:
            return self.transition_frame(ident[2], ident[3], ident[5], ident[6])
        action, quality, index = ident[1], ident[2], ident[3]
        if action in self._action_map and isinstance(index, int) and isinstance(quality, str):
            return self.rendered_frame(action, index, quality)
        return frame

    def streams_action(self, action: ActionKey) -> bool:
        """Whether playback should avoid waiting for cold frames or scaling on the GUI."""
        definition = self.definition(action)
        spec = self.spec(action)
        if spec.frame_count <= 1:
            return False
        fast = spec.cycle_ms < spec.frame_count * 33
        high_density = (definition.pixel_ratio or self.pixel_ratio) > 1
        for layer in definition.layers:
            aid = layer.atlas_id
            if self._atlas_cache.has_row_strips(aid):
                if self._atlas_cache.strip_pixel_size(aid) >= _ASYNC_PRELOAD_STRIP_PIXELS or (
                    high_density and fast
                ):
                    return True
            elif high_density and self._atlas_cache.pixel_size(aid) >= _ASYNC_PRELOAD_ATLAS_PIXELS:
                return True
        return False

    def resident_priority(self, action: ActionKey) -> int:
        definition = self._action_map.get(action)
        if definition is None:
            return 0
        if definition.role is ActionRole.IDLE:
            return 2
        if definition.role is ActionRole.BURST_MOVE:
            return 1
        return 0

    def prefers_resident_surfaces(
        self,
        action: ActionKey,
        scale_percent: int,
        screen_dpr: float,
        *,
        budget_bytes: int | None = None,
        cap_to_native: bool = False,
    ) -> bool:
        """Reserve reuse priority for idle or movement cycles whose scaled surfaces fit in budget."""
        budget = _RESIDENT_LOOP_BYTES if budget_bytes is None else max(1, int(budget_bytes))
        cache_key = (action, scale_percent, round(screen_dpr * 1000), budget, cap_to_native)
        with self._frame_cache_lock:
            cached = self._resident_surface_cache.get(cache_key)
        if cached is not None:
            return cached
        definition = self.definition(action)
        result = False
        if definition.role in {ActionRole.IDLE, ActionRole.MOVE, ActionRole.BURST_MOVE}:
            estimate = self._resident_action_bytes(action, scale_percent, screen_dpr, cap_to_native)
            if definition.role is not ActionRole.IDLE:
                idle_actions = {
                    self.idle_action_for(form) for form in self.forms_for_action(action)
                } or {self.idle_action}
                estimate += max(
                    self._resident_action_bytes(idle, scale_percent, screen_dpr, cap_to_native)
                    for idle in idle_actions
                )
            result = estimate <= budget
        with self._frame_cache_lock:
            self._resident_surface_cache[cache_key] = result
        return result

    def _resident_action_bytes(
        self, action: ActionKey, scale_percent: int, screen_dpr: float, cap_to_native: bool
    ) -> int:
        definition = self.definition(action)
        bounds = QRect()
        body_bounds = QRect()
        for layer in definition.layers:
            atlas = self._atlas_definitions[layer.atlas_id]
            width, height = _scaled_layer_size(atlas.cell_width, atlas.cell_height, layer.scale_percent)
            rect = QRect(*_layer_position(layer), width, height)
            bounds = bounds.united(rect)
            if layer.hit_test:
                body_bounds = rect
        pixel_ratio = max(1.0, float(definition.pixel_ratio or self.pixel_ratio))
        phys_w, phys_h = self._scaled_physical_size(
            bounds.width(), bounds.height(), pixel_ratio, scale_percent, screen_dpr, cap_to_native=cap_to_native
        )
        scaled_pixels = phys_w * phys_h
        extra_body_pixels = 0
        if len(definition.layers) > 1 and not body_bounds.isNull():
            bw, bh = self._scaled_physical_size(
                body_bounds.width(),
                body_bounds.height(),
                pixel_ratio,
                scale_percent,
                screen_dpr,
                cap_to_native=cap_to_native,
            )
            extra_body_pixels = bw * bh
        return (scaled_pixels + extra_body_pixels) * self.spec(action).frame_count * 4

    def needs_async_preload(
        self, action: ActionKey, effects_quality: str = "full"
    ) -> bool:
        """Return True when *action* requires decoding a large non-resident HD atlas or strip."""
        shared = self._native_surfaces()
        if shared is not None:
            if shared.contains_ready_key(((_NATIVE_SURFACE, (action, effects_quality, 0)), 0, 0, False)):
                return False
        else:
            with self._frame_cache_lock:
                if (action, effects_quality) in self._rendered_actions:
                    return False
                if (action, effects_quality, 0) in self._rendered_frame_cache:
                    return False
        definition = self._action_map.get(action)
        if definition is None:
            return False
        high_density = (definition.pixel_ratio or self.pixel_ratio) > 1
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
                if (high_density or large) and not self._atlas_cache.is_cell_resident(aid, row):
                    return True
            elif (
                high_density and self._atlas_cache.pixel_size(aid) >= _ASYNC_PRELOAD_ATLAS_PIXELS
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
        loop: bool | None = None,
    ) -> tuple[tuple[str, int], ...]:
        """Return upcoming non-resident (atlas_id, row) strips bounded to avoid evicting the active strip."""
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
            lookahead_frames = min(64, max(1, round(1000 * frame_count / definition.spec.cycle_ms)))
        max_strip_px = max(self._atlas_cache.strip_pixel_size(layer.atlas_id) for layer in layers)
        max_ahead = max(2, min(6, (_ATLAS_CACHE_PIXELS // max(1, max_strip_px)) - 2))
        upcoming = []
        checked: set[tuple[str, int]] = set()
        for idx in self.upcoming_frame_indices(action, frame_index, loop=loop, lookahead_frames=lookahead_frames):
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
                    if len(upcoming) >= max_ahead:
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
        if self._shared_frames is not None:
            self._shared_frames[2].clear()
        with self._frame_cache_lock:
            self._frame_cache_generation += 1
            self._rendered_actions.clear()
            self._rendered_frame_cache.clear()
            self._rendered_frame_pixels = 0
            self._last_streamed_frame = None
            self._prefetched_chunk = None
            self._last_transition_frame = None
            self._resident_surface_cache.clear()
            self._row_frames_cache.clear()
            self._transition_idle_cache.clear()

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

    def action_menu_details(self, form_key: str | None = None) -> dict[ActionKey, str]:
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

        def movement_weight(definition: PetActionDefinition) -> str:
            direction = definition.direction
            weight = definition.autoplay_weight
            total = movement_totals[direction]
            owner = self.form_for_action(definition.action_id, form_key)
            if owner is not None and len(self._form_definition(owner).move_actions_for(direction)) > 1:
                total = sum(action.autoplay_weight for action in self.movement_actions_for(owner, direction))
                if self._form_definition(owner).allow_wander is False:
                    weight = total = 0
            return _nominal_weight_text(weight, total, "同方向闲逛动作")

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
                weight = movement_weight(definition)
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
                weight = movement_weight(definition)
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
        return self._digit_labels(self.digit_shortcuts)

    def effective_digit_shortcuts(self, form_key: str) -> Mapping[int, ActionKey]:
        return self._effective_digits[form_key]

    def effective_digit_shortcut_labels(self, form_key: str) -> tuple[tuple[int, str], ...]:
        return self._digit_labels(self.effective_digit_shortcuts(form_key))

    def _digit_labels(self, shortcuts: Mapping[int, ActionKey]) -> tuple[tuple[int, str], ...]:
        labels: list[tuple[int, str]] = []
        for digit in (*range(1, 10), 0):
            action = shortcuts.get(digit)
            if action is ActionId.RANDOM:
                labels.append((digit, "按权重随机"))
            elif action is not None:
                labels.append((digit, self.definition(action).label))
        return tuple(labels)

    def _shortcut_interaction(self, form: PetFormDefinition, action: ActionKey) -> bool:
        definition = self.definition(action)
        return (
            action != form.idle_action
            and action not in self._auxiliary_actions
            and definition.role is ActionRole.INTERACTION
            and self.spec(action).loops is not None
        )

    @staticmethod
    def _shortcut_move(definition: PetActionDefinition) -> bool:
        # Static forms can contain invisible, zero-weight movement placeholders.
        return definition.show_in_menu or definition.autoplay_weight > 0

    def _resolve_digit_shortcuts(
        self, form: PetFormDefinition, declared: Mapping[int, ActionKey],
    ) -> dict[int, ActionKey]:
        slots: dict[int, ActionKey] = {0: ActionId.RANDOM, 1: form.idle_action}
        for digit, direction in ((2, 1), (3, -1)):
            move = next((
                definition.action_id
                for definition in self.movement_actions_for(form.key, direction)
                if self._shortcut_move(definition) and definition.action_id not in self._auxiliary_actions
            ), None)
            if move is not None:
                slots[digit] = move
        for digit in range(4, 10):
            if digit not in declared:
                continue
            action = declared[digit]
            owners = self.forms_for_action(action)
            definition = self.definition(action)
            if (owners and form.key not in owners) or action in self._auxiliary_actions:
                continue
            # An explicit shortcut can be the only manual entry point for a hidden move.
            if (
                action == form.idle_action
                or self._shortcut_interaction(form, action)
                or definition.role in {ActionRole.MOVE, ActionRole.BURST_MOVE}
            ):
                slots[digit] = action
        used = {action for digit, action in slots.items() if digit != 0}
        available = iter(dict.fromkeys(
            action for action in form.interaction_actions
            if action not in used and self._shortcut_interaction(form, action)
        ))
        for digit in range(4, 10):
            if digit not in declared and (action := next(available, None)) is not None:
                slots[digit] = action
        return slots

    def double_click_action(self, form_key: str) -> ActionKey | None:
        form = self._form_definition(form_key)
        if form_key in self.forms_for_action(ActionId.JUMP) and self._shortcut_interaction(form, ActionId.JUMP):
            return self.definition(ActionId.JUMP).action_id
        representative = self.representative_action_for(form_key)
        if self._shortcut_interaction(form, representative):
            return representative
        return next((action for action in form.interaction_actions if self._shortcut_interaction(form, action)), None)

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

    def showcase_actions(self, form_key: str | None = None) -> tuple[ActionKey, ...]:
        form = self._form_definition(self.default_form if form_key is None else form_key)
        candidates = dict.fromkeys(form.interaction_actions)
        helpers = {self._overlay_action}
        for change in self.transformations:
            helpers.update((change.enter_action, change.exit_action))
            if change.to_form == form.key:
                candidates.update(dict.fromkeys(choice.action_id for choice in change.resident_actions))
        for definition in self._action_definitions:
            helpers.update((definition.takeoff_action, definition.land_action))
        eligible = []
        for action in candidates:
            definition = self.definition(action)
            if (
                action not in helpers
                and not self.is_speaking_action(action)
                and definition.role is ActionRole.INTERACTION
                and (definition.show_in_menu or definition.autoplay_weight > 0)
                and definition.include_in_showcase
            ):
                eligible.append(action)
        return tuple(eligible)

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

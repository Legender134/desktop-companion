"""Compose the layers for the requested effects quality."""

from __future__ import annotations

from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QImage, QPainter

from ._animation_atlas import AtlasFrameError, _cell_coordinates
from ._pet_pack_files import _MAX_ATLAS_DIMENSION, _MAX_ATLAS_PIXELS
from .models import (
    ActionKey, PetActionDefinition, PetActionLayerDefinition, PetAtlasDefinition, RenderedFrame,
)


_PREFETCH_MAX_FRAMES = 8
_PREFETCH_MAX_PIXELS = 8_000_000
_LayerCells = dict[str, dict[tuple[int, int], QImage]]


def _scaled_layer_size(
    width: int, height: int, scale_percent: int
) -> tuple[int, int]:
    return round(width * scale_percent / 100), round(height * scale_percent / 100)


def _layer_position(layer: PetActionLayerDefinition) -> tuple[int, int]:
    return (
        layer.offset_x - round(layer.anchor_x * layer.scale_percent / 100),
        layer.offset_y - round(layer.anchor_y * layer.scale_percent / 100),
    )


def _local_frame_index(layer: PetActionLayerDefinition, index: int) -> int | None:
    return layer.frame_map[index] if layer.frame_map is not None else index


class _LayeredAnimationFrames:
    _prefetched_chunk: tuple[tuple[ActionKey, str], int, int, _LayerCells] | None = None

    def _compose_frames(
        self, action: ActionKey, effects_quality: str
    ) -> tuple[RenderedFrame, ...]:
        return tuple(
            self._compose_frame(action, index, effects_quality)
            for index in range(self.spec(action).frame_count)
        )

    def _compose_frame(
        self, action: ActionKey, frame_index: int, effects_quality: str
    ) -> RenderedFrame:
        definition = self._action_map[action]
        body_layer = next(layer for layer in definition.layers if layer.hit_test)
        layers = tuple(
            layer for layer in definition.layers
            if effects_quality == "full"
            or not layer.optional_in_simplified
            or layer is body_layer
        )
        bounds = []
        for layer in layers:
            visible = _local_frame_index(layer, frame_index) is not None
            if not visible and layer is not body_layer:
                continue
            atlas = self._atlas_definitions[layer.atlas_id]
            width, height = _scaled_layer_size(atlas.cell_width, atlas.cell_height, layer.scale_percent)
            x, y = _layer_position(layer)
            if visible:
                bounds.append((x, y, x + width, y + height))
            if not (0 < width <= _MAX_ATLAS_DIMENSION and 0 < height <= _MAX_ATLAS_DIMENSION
                    and width * height <= _MAX_ATLAS_PIXELS):
                raise AtlasFrameError(layer.atlas_id, ValueError("scaled layer exceeds supported dimensions"))
        if bounds:
            left, top, right, bottom = zip(*bounds)
            width, height = max(right) - min(left), max(bottom) - min(top)
            if (width > _MAX_ATLAS_DIMENSION or height > _MAX_ATLAS_DIMENSION or width * height > _MAX_ATLAS_PIXELS
                    or min(*left, *top) < -(2**31 - 1) or max(*right, *bottom) > 2**31 - 1):
                raise AtlasFrameError(body_layer.atlas_id, ValueError(f"layer canvas {width} x {height} exceeds supported dimensions"))
        prefetched = self._prefetch_layer_cells(definition, layers, frame_index, effects_quality)
        drawn_layers: list[tuple[PetActionLayerDefinition, int, QRect, QImage]] = []
        body_rect: QRect | None = None
        body_image: QImage | None = None
        for layer in layers:
            skip_layer = effects_quality == "simplified" and layer.optional_in_simplified
            local_index = _local_frame_index(layer, frame_index)
            if local_index is None:
                continue
            layer_image = self._layer_image(layer, local_index, prefetched)
            rect = self._layer_rect(layer, layer_image)
            if layer is body_layer:
                body_rect = rect
                body_image = self._image_with_opacity(
                    layer_image, layer.opacity_percent
                )
            if not skip_layer:
                drawn_layers.append((layer, local_index, rect, layer_image))

        if not drawn_layers:
            if not definition.wide_canvas or len(definition.layers) != 1:
                raise ValueError(f"action {definition.key} frame has no rendered layers")
            # A null frameMap cell is a transparent pose on the same canvas.
            body_image = self._transparent_body_image(body_layer)
            body_rect = self._layer_rect(body_layer, body_image)
            union = QRect(body_rect)
        else:
            union = QRect(drawn_layers[0][2])
            for _, _, rect, _ in drawn_layers[1:]:
                union = union.united(rect)
        if body_image is not None and (
            not drawn_layers or (len(drawn_layers) == 1 and drawn_layers[0][0] is body_layer)
        ):
            composed = body_image
        else:
            composed = QImage(
                union.width(), union.height(), QImage.Format.Format_ARGB32_Premultiplied
            )
            if composed.isNull():
                raise AtlasFrameError(body_layer.atlas_id, ValueError("could not allocate layer canvas"))
            composed.fill(Qt.GlobalColor.transparent)
            painter = QPainter(composed)
            for layer, _, rect, layer_image in drawn_layers:
                painter.setOpacity(layer.opacity_percent / 100)
                painter.drawImage(rect.topLeft() - union.topLeft(), layer_image)
            painter.end()

        if body_rect is None or body_image is None:
            body_image = self._transparent_body_image(body_layer)
            body_rect = self._layer_rect(body_layer, body_image)
        translated_body = body_rect.translated(-union.left(), -union.top())
        anchor = QPoint(-union.left(), -union.top())
        canonical_x_flipped = definition.mirror_of is not None
        if canonical_x_flipped:
            same_image = composed is body_image
            composed = composed.flipped(Qt.Orientation.Horizontal)
            body_image = (
                composed
                if same_image
                else body_image.flipped(Qt.Orientation.Horizontal)
            )
            translated_body = QRect(
                composed.width()
                - translated_body.x()
                - translated_body.width(),
                translated_body.y(),
                translated_body.width(),
                translated_body.height(),
            )
            anchor = QPoint(composed.width() - anchor.x(), anchor.y())
        identity = (
            self.pet_id,
            action,
            effects_quality,
            frame_index,
            tuple(
                (layer.atlas_id, local_index)
                for layer, local_index, _, _ in drawn_layers
            ),
        )
        return RenderedFrame(
            composed, body_image, translated_body, anchor, identity,
            pixel_ratio=definition.pixel_ratio or getattr(self, "pixel_ratio", 1.0),
            canonical_x_flipped=canonical_x_flipped,
        )

    def _prefetch_layer_cells(
        self,
        definition: PetActionDefinition,
        layers: tuple[PetActionLayerDefinition, ...],
        frame_index: int,
        quality: str,
    ) -> _LayerCells | None:
        atlas_ids = {layer.atlas_id for layer in layers}
        if len(atlas_ids) == 1 or self._atlas_cache.can_keep(atlas_ids):
            return None

        chunk_key = (definition.action_id, quality)
        with self._frame_cache_lock:
            generation = self._frame_cache_generation
            if self._prefetched_chunk is not None:
                key, start, end, images = self._prefetched_chunk
                if key == chunk_key and start <= frame_index < end:
                    return images
                self._prefetched_chunk = None
                del images

        pixels_per_frame = sum(
            self._atlas_definitions[layer.atlas_id].cell_width
            * self._atlas_definitions[layer.atlas_id].cell_height
            for layer in layers
        )
        count = max(1, min(_PREFETCH_MAX_FRAMES, _PREFETCH_MAX_PIXELS // pixels_per_frame))
        end = min(frame_index + count, self.spec(definition.action_id).frame_count)
        requested: dict[str, set[tuple[int, int]]] = {}
        for layer in layers:
            for index in range(frame_index, end):
                local_index = _local_frame_index(layer, index)
                if local_index is not None:
                    requested.setdefault(layer.atlas_id, set()).add(
                        self._cell_coordinates(layer, local_index)
                    )
        # Each atlas is decoded at most once per group, and the resulting cells
        # own their data independently of the raw atlas LRU.
        images = self._atlas_cache.copy_cells(requested)
        with self._frame_cache_lock:
            if generation == self._frame_cache_generation:
                self._prefetched_chunk = (chunk_key, frame_index, end, images)
        return images

    def _layer_image(
        self,
        layer: PetActionLayerDefinition,
        local_index: int,
        prefetched: _LayerCells | None,
    ) -> QImage:
        row, column = self._cell_coordinates(layer, local_index)
        if prefetched is None:
            image = self._atlas_cache.cell(layer.atlas_id, row, column)
        else:
            image = QImage(prefetched[layer.atlas_id][row, column])
        if layer.scale_percent != 100:
            image = image.scaled(
                *_scaled_layer_size(image.width(), image.height(), layer.scale_percent),
                Qt.AspectRatioMode.IgnoreAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            )
        return image

    def _cell_coordinates(
        self, layer: PetActionLayerDefinition, local_index: int
    ) -> tuple[int, int]:
        atlas_definition: PetAtlasDefinition = self._atlas_definitions[
            layer.atlas_id
        ]
        dimensions = self._atlas_dimensions[layer.atlas_id]
        return _cell_coordinates(atlas_definition, dimensions, layer, local_index)

    @staticmethod
    def _image_with_opacity(image: QImage, opacity_percent: int) -> QImage:
        if opacity_percent == 100:
            return image
        result = QImage(image.size(), QImage.Format.Format_ARGB32_Premultiplied)
        result.fill(Qt.GlobalColor.transparent)
        painter = QPainter(result)
        painter.setOpacity(opacity_percent / 100)
        painter.drawImage(0, 0, image)
        painter.end()
        return result

    def _transparent_body_image(self, layer: PetActionLayerDefinition) -> QImage:
        atlas_definition: PetAtlasDefinition = self._atlas_definitions[
            layer.atlas_id
        ]
        image = QImage(
            *_scaled_layer_size(
                atlas_definition.cell_width, atlas_definition.cell_height, layer.scale_percent
            ),
            QImage.Format.Format_ARGB32_Premultiplied,
        )
        image.fill(Qt.GlobalColor.transparent)
        return image

    @staticmethod
    def _layer_rect(
        layer: PetActionLayerDefinition, image: QImage
    ) -> QRect:
        return QRect(
            *_layer_position(layer),
            image.width(),
            image.height(),
        )

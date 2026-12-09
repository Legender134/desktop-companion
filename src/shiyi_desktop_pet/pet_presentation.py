"""Present frames and capture the window geometry needed by the input hook."""

from __future__ import annotations

import math
from collections import OrderedDict
from collections.abc import Callable, Iterator, Mapping, MutableMapping
from dataclasses import dataclass, replace

from PySide6.QtCore import QPoint, QRect, QRectF
from PySide6.QtGui import QImage, QScreen
from PySide6.QtWidgets import QApplication

from .animation_catalog import AnimationCatalog
from .geometry import Point, Rect, Size, clamp_position
from .models import RenderedFrame
from .pet_window import PetWindow
from .settings import AppSettings


@dataclass(frozen=True, slots=True)
class HoverSnapshot:
    """Complete UI-thread snapshot consumed atomically by the hook thread."""

    alpha: bytes
    width: int
    height: int
    bytes_per_line: int
    scale: float
    window_x: float
    window_y: float
    visible: bool
    cursor_x: float
    cursor_y: float

    cursor_hit: bool | None = None

    def hit_test(self) -> bool:
        if not self.visible:
            return False
        if self.cursor_hit is not None:
            return self.cursor_hit
        if self.scale <= 0:
            return False
        local_x = self.cursor_x - self.window_x
        local_y = self.cursor_y - self.window_y
        if not (
            0 <= local_x < self.width * self.scale
            and 0 <= local_y < self.height * self.scale
        ):
            return False
        source_x = int(local_x / self.scale)
        source_y = int(local_y / self.scale)
        if not (0 <= source_x < self.width and 0 <= source_y < self.height):
            return False
        offset = source_y * self.bytes_per_line + source_x
        return offset < len(self.alpha) and self.alpha[offset] > 0


_EMPTY_HOVER_SNAPSHOT = HoverSnapshot(
    alpha=b"",
    width=0,
    height=0,
    bytes_per_line=0,
    scale=1.0,
    window_x=0.0,
    window_y=0.0,
    visible=False,
    cursor_x=0.0,
    cursor_y=0.0,
)


def restore_window_position(
    settings: AppSettings,
    screens: Mapping[str, Rect],
    primary_name: str,
    pet_size: Size,
) -> tuple[str, Point]:
    """Restore a center-relative position and clamp it to an available screen."""
    if not screens:
        raise ValueError("at least one screen is required")
    selected_name = settings.screen_name if settings.screen_name in screens else primary_name
    if selected_name not in screens:
        selected_name = next(iter(screens))
    area = screens[selected_name]

    if settings.screen_name == "":
        position = Point(
            area.x + area.width - pet_size.width - 32,
            area.y + area.height - pet_size.height - 24,
        )
    else:
        relative_x = settings.relative_x if math.isfinite(settings.relative_x) else 0.5
        relative_y = settings.relative_y if math.isfinite(settings.relative_y) else 0.5
        position = Point(
            area.x + area.width * relative_x - pet_size.width / 2,
            area.y + area.height * relative_y - pet_size.height / 2,
        )
    return selected_name, clamp_position(position, pet_size, area)



class BodyAlphaCache(MutableMapping[tuple[object, ...], tuple[bytes, int]]):
    """Keep recently used immutable alpha buffers within two independent limits."""

    def __init__(self, *, max_entries: int = 256, max_bytes: int = 48 * 1024 * 1024):
        if max_entries < 0 or max_bytes < 0:
            raise ValueError("alpha cache limits must be nonnegative")
        self.max_entries = max_entries
        self.max_bytes = max_bytes
        self._byte_count = 0
        self._items: OrderedDict[tuple[object, ...], tuple[bytes, int]] = OrderedDict()

    @property
    def byte_count(self) -> int:
        return self._byte_count

    def __getitem__(self, key: tuple[object, ...]) -> tuple[bytes, int]:
        return self._items[key]

    def lookup(self, key: tuple[object, ...]) -> tuple[bytes, int] | None:
        value = self._items.get(key)
        if value is not None:
            self._items.move_to_end(key)
        return value

    def __setitem__(self, key: tuple[object, ...], value: tuple[bytes, int]) -> None:
        if key in self._items:
            del self[key]
        size = len(value[0])
        if self.max_entries == 0 or size > self.max_bytes:
            return
        self._items[key] = value
        self._byte_count += size
        while len(self._items) > self.max_entries or self._byte_count > self.max_bytes:
            _, (alpha, _) = self._items.popitem(last=False)
            self._byte_count -= len(alpha)

    def __delitem__(self, key: tuple[object, ...]) -> None:
        alpha, _ = self._items.pop(key)
        self._byte_count -= len(alpha)

    def __iter__(self) -> Iterator[tuple[object, ...]]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def clear(self) -> None:
        self._items.clear()
        self._byte_count = 0


class PetPresentation:
    """Own frame deduplication, the alpha cache, and the published snapshot."""

    def __init__(self, window: PetWindow) -> None:
        self.window = window
        self.alpha_cache = BodyAlphaCache()
        self.displayed_frame: tuple[tuple[object, ...], int, int] | None = None
        self.hover_snapshot = _EMPTY_HOVER_SNAPSHOT

    def show_frame(
        self, frame: RenderedFrame, scale_percent: int, *, preview: bool = False,
        prescaled: QImage | None = None, prescaled_mask: QImage | None = None,
    ) -> None:
        dpr_key = round(max(1.0, float(self.window.devicePixelRatioF())) * 1000)
        identity = (frame.identity, scale_percent, dpr_key)
        if self.displayed_frame != identity:
            self.window.set_frame(
                frame, scale_percent, preview=preview, prescaled=prescaled, prescaled_mask=prescaled_mask,
            )
            self.displayed_frame = identity

    @staticmethod
    def nearest_look_degrees(look_degrees: tuple[float, ...], degrees: float) -> float:
        step = 360.0 / len(look_degrees)
        return look_degrees[round(degrees / step) % len(look_degrees)]

    @staticmethod
    def cleanup_frame(catalog: AnimationCatalog, form: str | None = None) -> RenderedFrame:
        idle = catalog.idle_action_for(form if form is not None else catalog.default_form)
        return catalog.rendered_frame(idle, 0, "simplified").body_only()

    def release_render_buffers(self) -> None:
        self.window.release_render_buffers()
        self.hover_snapshot = _EMPTY_HOVER_SNAPSHOT
        self.displayed_frame = None
        self.alpha_cache.clear()

    def refresh_hover_snapshot(self, cursor: QPoint) -> None:
        frame = self.window.current_frame
        if frame is None:
            self.hover_snapshot = _EMPTY_HOVER_SNAPSHOT
            return
        body_global = self.window.body_global_rect()
        body_w = body_global.width()
        body_h = body_global.height()
        img_w = frame.body_image.width()
        img_h = frame.body_image.height()
        scale = body_w / img_w if img_w > 0 else 0.0
        x, y = cursor.x() - body_global.x(), cursor.y() - body_global.y()
        hit = False
        if body_w > 0 and body_h > 0 and 0 <= x < body_w and 0 <= y < body_h:
            sx, sy = int(x * img_w / body_w), int(y * img_h / body_h)
            if 0 <= sx < img_w and 0 <= sy < img_h:
                if getattr(frame, "mirrored", False):
                    sx = img_w - 1 - sx
                hit = frame.body_image.pixelColor(sx, sy).alpha() > 0
        visible = self.window.isVisible()
        cx, cy = float(cursor.x()), float(cursor.y())
        self.hover_snapshot = HoverSnapshot(
            alpha=b"",
            cursor_hit=hit,
            width=img_w,
            height=img_h,
            bytes_per_line=0,
            scale=scale,
            window_x=body_global.x(),
            window_y=body_global.y(),
            visible=visible,
            cursor_x=cx,
            cursor_y=cy,
        )

    def alpha_bytes(self, frame: RenderedFrame) -> tuple[bytes, int]:
        key = frame.identity
        cached = self.alpha_cache.lookup(key)
        if cached is not None:
            return cached
        image = frame.body_image.convertToFormat(QImage.Format.Format_Alpha8)
        result = bytes(image.constBits()), image.bytesPerLine()
        self.alpha_cache[key] = result
        return result


def rect_from_qrect(rect: QRect | QRectF) -> Rect:
    return Rect(float(rect.x()), float(rect.y()), float(rect.width()), float(rect.height()))


def center_position(area: Rect, pet_size: Size) -> Point:
    return clamp_position(
        Point(
            area.x + (area.width - pet_size.width) / 2,
            area.y + (area.height - pet_size.height) / 2,
        ),
        pet_size,
        area,
    )


class ScreenPlacement:
    """Translate Qt desktop geometry into the pet's screen-relative settings."""

    def __init__(
        self, qapp: QApplication, screen_at: Callable[[QPoint], QScreen | None]
    ) -> None:
        self._qapp = qapp
        self._screen_at = screen_at

    def name_for_screen(self, target: QScreen) -> str:
        for index, screen in enumerate(self._qapp.screens()):
            if screen is target:
                return screen.name() or f"screen-{index}"
        name = getattr(target, "name", lambda: "")()
        return name or "screen-0"

    def rectangles(self) -> tuple[dict[str, Rect], str]:
        screens = {
            self.name_for_screen(screen): rect_from_qrect(screen.availableGeometry())
            for screen in self._qapp.screens()
        }
        primary = self._qapp.primaryScreen()
        if not screens or primary is None:
            raise RuntimeError("no screen is available")
        return screens, self.name_for_screen(primary)

    def _select_screen(self, point: QPoint) -> QScreen | None:
        return self._screen_at(point) or self._qapp.primaryScreen()

    def area_at(self, point: QPoint) -> Rect:
        screen = self._select_screen(point)
        if screen is None:
            raise RuntimeError("no screen is available")
        return rect_from_qrect(screen.availableGeometry())

    def save_position(self, body: QRectF, settings: AppSettings) -> AppSettings:
        center = body.center()
        screen = self._select_screen(center.toPoint())
        if screen is None:
            return settings
        area = rect_from_qrect(screen.availableGeometry())
        relative_x = (center.x() - area.x) / area.width if area.width > 0 else 0.5
        relative_y = (center.y() - area.y) / area.height if area.height > 0 else 0.5
        return replace(
            settings,
            screen_name=self.name_for_screen(screen),
            relative_x=min(1.0, max(0.0, relative_x)),
            relative_y=min(1.0, max(0.0, relative_y)),
        )

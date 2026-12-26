"""Validate and resolve hit zones on the canonical body canvas."""

from collections.abc import Callable
from dataclasses import dataclass, field
from fractions import Fraction
from math import lcm
import re
import time

from ._pet_pack_files import _ACTION_KEY, _is_number_between


_ZONE_ID = r"[a-z][A-Za-z0-9_-]{0,63}"
_ZONE_ID_RE = re.compile(_ZONE_ID)
_VOICE_TRIGGER_RE = re.compile(rf"(?:hit:)?{_ZONE_ID}")
_Point = tuple[Fraction, Fraction]
_Bounds = tuple[float, float, float, float]
_Edge = tuple[float, float, float, float, int, int, int]


@dataclass(frozen=True)
class HitZoneActionChoice:
    action: str
    weight: int


@dataclass(frozen=True)
class HitZoneDefinition:
    id: str
    rect: tuple[float, float, float, float] | None
    polygon: tuple[tuple[float, float], ...] | None
    priority: int
    actions: tuple[HitZoneActionChoice, ...]
    cooldown_ms: int
    voice_trigger: str
    _bounds: _Bounds = field(init=False, repr=False, compare=False)
    _edges: tuple[_Edge, ...] = field(init=False, repr=False, compare=False, default=())
    _rect_end: _Point | None = field(init=False, repr=False, compare=False, default=None)

    def __post_init__(self) -> None:
        if self.rect is not None:
            x, y, width, height = self.rect
            left, top = _exact_point(x, y)
            w, h = _exact_point(width, height)
            end = left + w, top + h
            object.__setattr__(self, "_rect_end", end)
            bounds = x, y, float(end[0]), float(end[1])
        elif self.polygon:
            xs, ys = zip(*self.polygon)
            bounds = min(xs), min(ys), max(xs), max(ys)
            vertices = tuple(_exact_point(x, y) for x, y in self.polygon)
            edges = []
            for (x, y), (u, v) in zip(vertices, (*vertices[1:], vertices[0])):
                # Exact orientation is sign(A*nx + B*ny + C). Clear the
                # positive denominators once so the ray test uses integers.
                a, b, c = y - v, u - x, x * v - u * y
                scale = lcm(a.denominator, b.denominator, c.denominator)
                edges.append((float(x), float(y), float(u), float(v),
                              int(a * scale), int(b * scale), int(c * scale)))
            object.__setattr__(self, "_edges", tuple(edges))
        else:
            bounds = 1, 1, 0, 0
        object.__setattr__(self, "_bounds", bounds)

    def contains(self, nx: float, ny: float) -> bool:
        if not (_is_number_between(nx, 0.0, 1.0) and _is_number_between(ny, 0.0, 1.0)):
            return False
        return self._in_bounds(nx, ny) and self._contains(nx, ny, _exact_point(nx, ny))

    def _in_bounds(self, nx: float, ny: float) -> bool:
        left, top, right, bottom = self._bounds
        return left <= nx <= right and top <= ny <= bottom

    def _contains(self, nx: float, ny: float, point: _Point) -> bool:
        if self._rect_end is not None:
            return point[0] <= self._rect_end[0] and point[1] <= self._rect_end[1]
        if not self._edges:
            return False
        px, py = point
        ix, iy = px.numerator * py.denominator, py.numerator * px.denominator
        denominator = px.denominator * py.denominator
        inside = False
        for x, y, u, v, a, b, c in self._edges:
            if not (y <= ny <= v or v <= ny <= y):
                continue
            side = a * ix + b * iy + c * denominator
            if side == 0 and (x <= nx <= u or u <= nx <= x):
                return True
            if (y > ny) != (v > ny) and (side > 0) == (v > y):
                inside = not inside
        return inside


@dataclass(frozen=True)
class BodyHit:
    instance_id: str
    generation: int
    form_id: str
    nx: float
    ny: float
    local_pos: tuple[float, float]
    zone_eligible: bool = True


@dataclass(frozen=True)
class HitZoneResult:
    zone: HitZoneDefinition | None
    suppressed: bool = False


class HitZoneResolver:
    """Resolve the topmost zone before checking its cooldown."""

    def __init__(self, clock: Callable[[], float] = time.monotonic, *,
                 groups: tuple[tuple[HitZoneDefinition, ...], ...] = ()) -> None:
        self._clock = clock
        self._cooldowns: dict[tuple[str, str, str], int] = {}
        self._groups = {id(group): (group, self._sorted(group)) for group in groups}
        self._last_group = None

    @staticmethod
    def _sorted(zones: tuple[HitZoneDefinition, ...]) -> tuple[HitZoneDefinition, ...]:
        return tuple(sorted(zones, key=lambda item: item.priority, reverse=True))

    def resolve(
        self, hit: BodyHit, zones: tuple[HitZoneDefinition, ...]
    ) -> HitZoneResult:
        nx, ny = hit.nx, hit.ny
        if not (_is_number_between(nx, 0.0, 1.0) and _is_number_between(ny, 0.0, 1.0)):
            return HitZoneResult(None)
        group = self._groups.get(id(zones))
        if group is None:
            # Callers without a catalog may supply a fresh tuple per hit.
            group = self._last_group
            if group is None or group[0] is not zones:
                self._last_group = group = (zones, self._sorted(zones))
        point = None
        for zone in group[1]:
            if not zone._in_bounds(nx, ny):
                continue
            if point is None:
                point = _exact_point(nx, ny)
            if not zone._contains(nx, ny, point):
                continue
            if zone.cooldown_ms:
                key = (hit.instance_id, hit.form_id, zone.id)
                now_ns = round(self._clock() * 1_000_000_000)
                deadline_ns = self._cooldowns.get(key)
                if deadline_ns is not None and now_ns < deadline_ns:
                    return HitZoneResult(zone, suppressed=True)
                self._cooldowns[key] = now_ns + zone.cooldown_ms * 1_000_000
            return HitZoneResult(zone)
        return HitZoneResult(None)


def parse_hit_zones(value: object, prefix: str) -> tuple[HitZoneDefinition, ...]:
    if not isinstance(value, list) or len(value) > 32:
        raise ValueError(f"{prefix} must be an array of up to 32 zones")

    zones: list[HitZoneDefinition] = []
    ids: set[str] = set()
    fields = {"id", "rect", "polygon", "priority", "actions", "cooldownMs", "voiceTrigger"}
    for index, entry in enumerate(value):
        name = f"{prefix}[{index}]"
        if not isinstance(entry, dict) or set(entry) - fields:
            raise ValueError(f"{name} must match the documented hit zone fields")
        zone_id = entry.get("id")
        if not isinstance(zone_id, str) or _ZONE_ID_RE.fullmatch(zone_id) is None:
            raise ValueError(f"{name}.id must be a safe zone id")
        if zone_id in ids:
            raise ValueError(f"{name}.id duplicates hit zone {zone_id}")
        ids.add(zone_id)
        if ("rect" in entry) == ("polygon" in entry):
            raise ValueError(f"{name} must contain exactly one of rect or polygon")
        rect = _parse_rect(entry["rect"], f"{name}.rect") if "rect" in entry else None
        polygon = _parse_polygon(entry["polygon"], f"{name}.polygon") if "polygon" in entry else None

        priority = entry.get("priority", 0)
        if type(priority) is not int:
            raise ValueError(f"{name}.priority must be an integer")
        cooldown_ms = entry.get("cooldownMs", 0)
        if type(cooldown_ms) is not int or cooldown_ms < 0:
            raise ValueError(f"{name}.cooldownMs must be a non-negative integer")
        voice_trigger = entry.get("voiceTrigger", f"hit:{zone_id}")
        if not isinstance(voice_trigger, str) or _VOICE_TRIGGER_RE.fullmatch(voice_trigger) is None:
            raise ValueError(f"{name}.voiceTrigger must be a safe trigger id")
        actions = _parse_actions(entry.get("actions"), f"{name}.actions")
        zones.append(HitZoneDefinition(zone_id, rect, polygon, priority, actions, cooldown_ms, voice_trigger))
    return tuple(zones)


def _parse_actions(value: object, name: str) -> tuple[HitZoneActionChoice, ...]:
    if not isinstance(value, list) or not value:
        raise ValueError(f"{name} must contain at least one action choice")
    choices: list[HitZoneActionChoice] = []
    for index, entry in enumerate(value):
        if not isinstance(entry, dict) or set(entry) != {"action", "weight"}:
            raise ValueError(f"{name}[{index}] must contain action and weight")
        action, weight = entry["action"], entry["weight"]
        if not isinstance(action, str) or _ACTION_KEY.fullmatch(action) is None:
            raise ValueError(f"{name}[{index}].action must be a safe action id")
        if type(weight) is not int or weight <= 0:
            raise ValueError(f"{name}[{index}].weight must be a positive integer")
        choices.append(HitZoneActionChoice(action, weight))
    return tuple(choices)


def _parse_rect(value: object, name: str) -> tuple[float, float, float, float]:
    if not _normalized_array(value, 4):
        raise ValueError(f"{name} must contain four finite numbers from 0 to 1")
    x, y, width, height = map(float, value)
    exact_x, exact_y = _exact_point(x, y)
    exact_width, exact_height = _exact_point(width, height)
    if width <= 0 or height <= 0 or exact_x + exact_width > 1 or exact_y + exact_height > 1:
        raise ValueError(f"{name} must have positive dimensions and fit within the unit square")
    return x, y, width, height


def _parse_polygon(value: object, name: str) -> tuple[tuple[float, float], ...]:
    if not isinstance(value, list) or not 3 <= len(value) <= 16:
        raise ValueError(f"{name} must contain 3 through 16 vertices")
    if not all(_normalized_array(vertex, 2) for vertex in value):
        raise ValueError(f"{name} vertices must each contain two finite numbers from 0 to 1")
    polygon = tuple((float(x), float(y)) for x, y in value)
    vertices = tuple(_exact_point(x, y) for x, y in polygon)
    if len(set(vertices)) != len(vertices):
        raise ValueError(f"{name} vertices must be distinct")
    edges = tuple(zip(vertices, (*vertices[1:], vertices[0])))
    if sum(start[0] * end[1] - start[1] * end[0] for start, end in edges) <= 0:
        raise ValueError(f"{name} must have positive signed area")
    for index, (start, end) in enumerate(edges):
        previous = vertices[index - 1]
        if _orientation(previous, start, end) == 0 and not _within_segment(previous, end, start):
            raise ValueError(f"{name} has overlapping adjacent edges")
    for index, (start, end) in enumerate(edges):
        # Adjacent edges meet at a shared vertex and are checked separately.
        end_index = len(edges) - 1 if index == 0 else len(edges)
        for other_start, other_end in edges[index + 2:end_index]:
            if _segments_intersect(start, end, other_start, other_end):
                raise ValueError(f"{name} must not self-intersect")
    return polygon


def _normalized_array(value: object, length: int) -> bool:
    return isinstance(value, list) and len(value) == length and all(
        _is_number_between(item, 0.0, 1.0) for item in value
    )


def _exact_point(x: float, y: float) -> _Point:
    return Fraction(str(x)), Fraction(str(y))


def _orientation(start: _Point, end: _Point, point: _Point) -> Fraction:
    return (end[0] - start[0]) * (point[1] - start[1]) - (end[1] - start[1]) * (point[0] - start[0])


def _within_segment(start: _Point, end: _Point, point: _Point) -> bool:
    return (
        min(start[0], end[0]) <= point[0] <= max(start[0], end[0])
        and min(start[1], end[1]) <= point[1] <= max(start[1], end[1])
    )


def _segments_intersect(a: _Point, b: _Point, c: _Point, d: _Point) -> bool:
    ab_c, ab_d = _orientation(a, b, c), _orientation(a, b, d)
    cd_a, cd_b = _orientation(c, d, a), _orientation(c, d, b)
    return (
        (ab_c * ab_d < 0 and cd_a * cd_b < 0)
        or (ab_c == 0 and _within_segment(a, b, c))
        or (ab_d == 0 and _within_segment(a, b, d))
        or (cd_a == 0 and _within_segment(c, d, a))
        or (cd_b == 0 and _within_segment(c, d, b))
    )

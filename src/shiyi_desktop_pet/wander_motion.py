"""Plan and apply movement, including the takeoff and landing phases."""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING

from .animation_catalog import AnimationCatalog
from .geometry import Point, Rect, clamp_position
from .models import ActionKey, ActionRole, PetActionDefinition, PetSequenceDefinition
from .wander import WanderPlanner

if TYPE_CHECKING:
    from .app import DesktopPetApplication
    from .pet_instance import PetInstance
    from .models import AnimationSpec

    PetRuntime = DesktopPetApplication | PetInstance


_MOVEMENT_SPEED = {"slow": 75.0, "normal": 120.0, "fast": 180.0}


def motion_delay_ms(app: PetRuntime, started_ms: int, now_ms: int, pose_delay_ms: int) -> int:
    """Wake for either the next screen sample or the next authored pose.

    Phase-lock samples to the start of travel, so a pose boundary (or a late
    callback) cannot shift the next sample. Keep fractional periods until the
    final projection onto the integer playback timeline, e.g. 160 Hz produces
    boundaries at 6, 13, 19, 25 ms. Geometry remains under Qt's control.
    """
    window = getattr(app, "window", None)
    screen = window.screen() if window is not None else None
    refresh = screen.refreshRate() if screen is not None else 0.0
    if not math.isfinite(refresh) or refresh <= 0:
        return 16 if pose_delay_ms > 18 else pose_delay_ms
    period = 1000.0 / min(165.0, refresh)
    elapsed = max(0, now_ms - started_ms)
    # The current tick already sampled geometry. Do not wake again 1 ms
    # later when the media and display round a shared boundary differently.
    sample = math.floor((elapsed + 1.5) / period) + 1
    until_sample = math.floor(sample * period + 0.5) - elapsed
    return pose_delay_ms if pose_delay_ms - until_sample <= 1 else until_sample


def movement_speed(app: PetRuntime) -> float:
    speed = _MOVEMENT_SPEED.get(app._settings.movement_speed, _MOVEMENT_SPEED["normal"])
    return speed * getattr(app, "scale_percent", app._settings.scale_percent) / 100.0


def interpolate_position(start: Point, target: Point, progress: float) -> Point:
    return Point(
        start.x + (target.x - start.x) * progress,
        start.y + (target.y - start.y) * progress,
    )


def _burst_target(
    current: Point, target: Point, definition: PetActionDefinition, usable_height: float,
    *, max_distance: float | None = None,
) -> Point:
    delta_y = target.y - current.y
    max_delta_y = abs(delta_y)
    if definition.max_vertical_ratio is not None:
        max_delta_y = min(max_delta_y, usable_height * definition.max_vertical_ratio)
    if max_distance is not None:
        remaining_y = math.sqrt(max(0.0, max_distance**2 - (target.x - current.x)**2))
        max_delta_y = min(max_delta_y, remaining_y)
    if max_delta_y == abs(delta_y):
        return target
    return Point(target.x, current.y + math.copysign(max_delta_y, delta_y))


def transition_action(
    catalog: AnimationCatalog, move_action: ActionKey, phase: str
) -> ActionKey | None:
    if not isinstance(move_action, str):
        return None
    try:
        definition = catalog.definition(move_action)
    except KeyError:
        return None
    if definition.role is not ActionRole.MOVE:
        return None
    return definition.takeoff_action if phase == "takeoff" else definition.land_action


def _explicit_mirror(
    catalog: AnimationCatalog, definition: PetActionDefinition
) -> ActionKey | None:
    if definition.mirror_of is not None:
        return definition.mirror_of
    return next((
        action for action in catalog.action_ids
        if catalog.definition(action).mirror_of == definition.action_id
    ), None)


def _move_for_transitions(
    catalog: AnimationCatalog, direction: int, takeoff: ActionKey | None, land: ActionKey | None
) -> ActionKey | None:
    if takeoff is None and land is None:
        return None
    matches = [
        candidate.action_id
        for candidate in catalog.movement_actions(direction, include_burst=False)
        if (candidate.takeoff_action, candidate.land_action) == (takeoff, land)
    ]
    return matches[0] if len(matches) == 1 else None


def _paired_move(
    catalog: AnimationCatalog, source: PetActionDefinition, form_key: str
) -> ActionKey | None:
    form_matches: set[ActionKey] = set()
    for form in catalog.forms:
        right, left = form.move_right_action, form.move_left_action
        if source.direction < 0:
            right, left = left, right
        if right == source.action_id and left is not None:
            if form.key == form_key:
                return left
            form_matches.add(left)
    mirror = _explicit_mirror(catalog, source)
    if mirror is not None:
        return mirror
    if len(form_matches) == 1:
        return next(iter(form_matches))

    takeoff, land = source.takeoff_action, source.land_action
    opposite_takeoff = _explicit_mirror(catalog, catalog.definition(takeoff)) if takeoff else None
    opposite_land = _explicit_mirror(catalog, catalog.definition(land)) if land else None
    return _move_for_transitions(catalog, -source.direction, opposite_takeoff, opposite_land)


def _shared_atlas_move_pair(
    catalog: AnimationCatalog, source: PetActionDefinition, form_key: str
) -> tuple[PetActionDefinition, PetActionDefinition] | None:
    # Script-only actions can use the same atlas frames as the form's looping move.
    if not source.layers:
        return None
    frame_count = catalog.spec(source.action_id).frame_count
    form_moves = catalog.movement_actions_for(form_key, source.direction, include_burst=False)
    pairs: dict[ActionKey, PetActionDefinition] = {}
    for candidate in catalog.movement_actions(source.direction, include_burst=False):
        if (
            candidate.action_id != source.action_id
            and candidate.layers == source.layers
            and (candidate.mirror_of is None) == (source.mirror_of is None)
            and catalog.spec(candidate.action_id).frame_count == frame_count
        ):
            opposite = _paired_move(catalog, candidate, form_key)
            if opposite is not None:
                if candidate in form_moves:
                    return candidate, catalog.definition(opposite)
                pairs[opposite] = candidate
    if len(pairs) == 1:
        opposite, candidate = next(iter(pairs.items()))
        return candidate, catalog.definition(opposite)
    return None


def _sequence_move_pair(
    catalog: AnimationCatalog, source: PetActionDefinition, form_key: str,
    takeoff: PetActionDefinition | None, land: PetActionDefinition | None,
) -> tuple[ActionKey, PetActionDefinition, PetActionDefinition] | None:
    """Choose the performed move and find its form's takeoff and landing bindings."""
    opposite = _paired_move(catalog, source, form_key)
    if opposite is None and takeoff is not None and land is not None:
        opposite_takeoff = _explicit_mirror(catalog, takeoff)
        opposite_land = _explicit_mirror(catalog, land)
        if opposite_takeoff is not None and opposite_land is not None:
            opposite = _move_for_transitions(catalog, -source.direction, opposite_takeoff, opposite_land)

    # A finite cruise can declare a mirror and still leave the phase bindings to
    # the corresponding pair of form movement actions.
    shared_pair = _shared_atlas_move_pair(catalog, source, form_key)
    if opposite is not None:
        authored_binding, opposite_binding = shared_pair or (source, catalog.definition(opposite))
        return opposite, authored_binding, opposite_binding
    if shared_pair is not None:
        authored_binding, opposite_binding = shared_pair
        return opposite_binding.action_id, authored_binding, opposite_binding
    return None


def mirrored_sequence_actions(
    app: PetRuntime, sequence: PetSequenceDefinition, speed_multiplier: float
) -> tuple[ActionKey, ...]:
    """Find a complete mirrored sequence when the opening direction has little room."""
    catalog = app.catalog
    steps = sequence.steps_for(app._current_form())
    definitions = tuple(catalog.definition(step.action_id) for step in steps)
    moves = [
        (step, definition)
        for step, definition in zip(steps, definitions)
        if definition.role is ActionRole.MOVE and definition.direction
    ]
    if not moves:
        return ()
    direction = moves[0][1].direction
    cruise_ms = 0
    for step, definition in moves:
        if definition.direction != direction:
            break
        spec = catalog.spec(step.action_id)
        cruise_ms += spec.cycle_ms * (spec.loops or 1) * step.repeat_count
    area, pet = app._current_screen_area(), app._pet_size()
    start = clamp_position(app._pet_position(), pet, area)
    left_room = start.x - area.x
    right_room = max(0.0, area.width - pet.width) - left_room
    forward, backward = (right_room, left_room) if direction > 0 else (left_room, right_room)
    distance = movement_speed(app) * cruise_ms * speed_multiplier / 1000.0
    if forward >= max(pet.width * 1.5, distance * 0.5) or backward <= forward:
        return ()

    action_ids = {step.action_id for step in steps}
    actions: list[ActionKey | None] = []
    transitions: dict[ActionKey, ActionKey] = {}
    form_key = app._current_form()
    for index, (step, definition) in enumerate(zip(steps, definitions)):
        mirror = None
        if definition.role is ActionRole.MOVE:
            before = definitions[index - 1] if index > 0 else None
            after = definitions[index + 1] if index + 1 < len(definitions) else None
            pair = _sequence_move_pair(catalog, definition, form_key, before, after)
            if pair is None:
                return ()
            mirror, source_binding, opposite_binding = pair
            opposite = catalog.definition(mirror)
            for original, replacement, source_phase, opposite_phase in (
                (definition.takeoff_action, opposite.takeoff_action,
                 source_binding.takeoff_action, opposite_binding.takeoff_action),
                (definition.land_action, opposite.land_action,
                 source_binding.land_action, opposite_binding.land_action),
            ):
                original = original or source_phase
                if original is None or original not in action_ids:
                    continue
                if replacement is None and original == source_phase:
                    replacement = opposite_phase
                replacement = replacement or _explicit_mirror(catalog, catalog.definition(original))
                if replacement is None or transitions.get(original, replacement) != replacement:
                    return ()
                transitions[original] = replacement
        elif definition.role is ActionRole.BURST_MOVE:
            mirror = (
                catalog.bound_burst_for(form_key, -definition.direction)
                if catalog.has_form_bursts else _explicit_mirror(catalog, definition)
            )
            if mirror is None:
                return ()
        actions.append(mirror)
        if step.form_after is not None:
            form_key = step.form_after
    return tuple(
        mirror or transitions.get(definition.action_id)
        or _explicit_mirror(catalog, definition) or definition.action_id
        for mirror, definition in zip(actions, definitions)
    )


class WanderMotion:
    """Own trajectory and burst state while the application supplies time and frames."""

    def __init__(self, planner: WanderPlanner) -> None:
        self.planner = planner
        self.target: Point | None = None
        self.direction: int = 0
        self.area: Rect | None = None
        self.action: ActionKey | None = None
        self.phase: str | None = None
        self.position: Point | None = None
        self.start: Point | None = None
        self.manual_burst_start: Point | None = None
        self.manual_burst_target: Point | None = None
        self._active_screen_area: Rect | None = None

    def reset(self) -> None:
        self.target = None
        self.direction = 0
        self.area = None
        self.action = None
        self.phase = None
        self.position = None
        self.start = None
        self._active_screen_area = None

    def invalidate_screen_cache(self) -> None:
        self._active_screen_area = None

    def _cached_screen_area(
        self, app: PetRuntime, position: Point | None = None
    ) -> Rect:
        area = self._active_screen_area
        if area is not None:
            if position is None:
                return area
            if (
                area.x <= position.x <= area.x + area.width
                and area.y <= position.y <= area.y + area.height
            ):
                return area
        area = app._current_screen_area()
        self._active_screen_area = area
        return area

    @staticmethod
    def weight(app: PetRuntime, definition: PetActionDefinition) -> int:
        weight = definition.autoplay_weight
        if definition.role is ActionRole.MOVE and app.catalog.allows_wander_for(app._current_form()):
            # Wander-enabled legacy packs supply an ordinary move as a fallback.
            weight = max(1, weight)
        return app._effective_action_weight(definition.action_id, weight)

    def can_wander(self, app: PetRuntime) -> bool:
        form = next(form for form in app.catalog.forms if form.key == app._current_form())
        return form.allow_wander is not False and any(
            self.weight(app, definition) > 0
            for direction in (-1, 1)
            for definition in self.movement_actions(app, direction)
        )

    def choose_action(
        self, app: PetRuntime, direction: int, distance: float,
        last_played_ms: Mapping[ActionKey, int],
    ) -> ActionKey | None:
        return self._choose_action(app, direction, last_played_ms, lambda _: distance)

    def _choose_action(
        self, app: PetRuntime, direction: int, last_played_ms: Mapping[ActionKey, int],
        burst_distance: Callable[[PetActionDefinition], float | None],
    ) -> ActionKey | None:
        now_ms = app._now_ms()
        weighted: list[tuple[ActionKey, int]] = []
        normal_fallbacks: list[PetActionDefinition] = []
        for definition in self.movement_actions(app, direction):
            weight = self.weight(app, definition)
            if weight <= 0:
                continue
            if definition.role is ActionRole.BURST_MOVE:
                distance = burst_distance(definition)
                if distance is None or distance < definition.min_distance:
                    continue
                last_played = last_played_ms.get(definition.action_id)
                if (
                    last_played is not None
                    and now_ms - last_played < definition.cooldown_ms
                ):
                    continue
            else:
                normal_fallbacks.append(definition)
                last_played = last_played_ms.get(definition.action_id)
                if (
                    last_played is not None
                    and now_ms - last_played < definition.cooldown_ms
                ):
                    continue
            weighted.append((definition.action_id, weight))
        if not any(
            app.catalog.definition(action).role is ActionRole.MOVE
            for action, _ in weighted
        ) and normal_fallbacks:
            fallback = normal_fallbacks[0]
            weighted.insert(0, (fallback.action_id, self.weight(app, fallback)))
        if not weighted:
            # Legacy callers also query manually usable motion in non-wandering forms.
            # The automatic planner cannot reach this fallback with an empty pool.
            overrides = app._settings.overrides_for(app.catalog.pet_id).action_weights
            if not self.can_wander(app) and not any(
                definition.action_id in overrides
                for side in (-1, 1)
                for definition in self.movement_actions(app, side)
            ):
                return next((
                    definition.action_id
                    for definition in self.movement_actions(app, direction, include_burst=False)
                ), None)
            return None
        target = app._rng.randint(1, sum(weight for _, weight in weighted))
        for action, weight in weighted:
            target -= weight
            if target <= 0:
                return action
        raise RuntimeError("could not choose a movement action")

    def choose_ratio_plan(
        self, app: PetRuntime, current: Point, target: Point,
        direction: int, area: Rect, last_played_ms: Mapping[ActionKey, int], *,
        max_distance: float | None = None,
    ) -> tuple[ActionKey, Point, int] | None:
        pet = app._pet_size()
        min_x = area.x
        max_x = max(area.x, area.x + area.width - pet.width)
        if max_x <= min_x:
            return None

        now_ms = app._now_ms()
        burst: PetActionDefinition | None = None
        burst_distance = 0.0
        for candidate_direction in (direction, -direction):
            room = (
                max_x - current.x
                if candidate_direction > 0
                else current.x - min_x
            )
            for definition in self.movement_actions(app, candidate_direction):
                ratio = definition.travel_distance_ratio
                if (
                    definition.role is not ActionRole.BURST_MOVE
                    or ratio is None
                    or self.weight(app, definition) <= 0
                ):
                    continue
                desired_distance, _ = self._burst_geometry(app, definition, area.width, pet.width)
                if max_distance is not None:
                    desired_distance = min(desired_distance, max_distance)
                distance = min(desired_distance, room)
                if distance <= 0 or distance < definition.min_distance:
                    continue
                last_played = last_played_ms.get(definition.action_id)
                if (
                    last_played is not None
                    and now_ms - last_played < definition.cooldown_ms
                ):
                    continue
                # First try the full authored distance in either direction. If
                # neither side fits, use the longest eligible run to the edge.
                full_distance = distance == desired_distance
                if full_distance or distance > burst_distance:
                    burst, burst_distance = definition, distance
                if full_distance:
                    break
            else:
                continue
            break
        if burst is None:
            return None

        eligible_normals: list[tuple[ActionKey, int]] = []
        normal_fallbacks: list[tuple[ActionKey, int]] = []
        for normal in self.movement_actions(app, direction, include_burst=False):
            normal_weight = self.weight(app, normal)
            if normal_weight <= 0:
                continue
            normal_fallbacks.append((normal.action_id, normal_weight))
            last_played = last_played_ms.get(normal.action_id)
            if last_played is not None and now_ms - last_played < normal.cooldown_ms:
                continue
            eligible_normals.append((normal.action_id, normal_weight))
        normals = eligible_normals or (normal_fallbacks[:1] if normal_fallbacks else [])
        if normals:
            normal_total = sum(w for _, w in normals)
            total_weight = normal_total + self.weight(app, burst)
            pick = app._rng.randint(1, total_weight)
            if pick <= normal_total:
                for action_id, w in normals:
                    pick -= w
                    if pick <= 0:
                        return action_id, target, direction

        target_x = current.x + burst.direction * burst_distance
        endpoint = _burst_target(
            current, Point(target_x, target.y), burst, max(0.0, area.height - pet.height),
            max_distance=max_distance,
        )
        planned = clamp_position(endpoint, pet, area)
        return burst.action_id, planned, burst.direction

    def plan(self, app: PetRuntime, distance_ratio: float | None) -> bool:
        area = app._current_screen_area()
        pet_size = app._pet_size()
        current = clamp_position(app._pet_position(), pet_size, area)
        max_distance = (
            None
            if distance_ratio is None
            else max(0.0, area.width - pet_size.width) * distance_ratio
        )
        target = self.planner.choose_target(
            current, pet_size, area, max_distance=max_distance
        )
        if target.direction == 0:
            self.reset()
            return False
        plan = app._choose_ratio_wander_plan(
            current, target.position, target.direction, area, max_distance=max_distance
        )
        if plan is None:
            destinations: dict[ActionKey, Point] = {}

            def burst_distance(definition: PetActionDefinition) -> float | None:
                # The ratio planner already checked the available horizontal runway.
                if definition.travel_distance_ratio is not None:
                    return None
                endpoint = _burst_target(
                    current, target.position, definition, max(0.0, area.height - pet_size.height),
                )
                destinations[definition.action_id] = endpoint
                return math.hypot(endpoint.x - current.x, endpoint.y - current.y)

            action = self._choose_action(
                app, target.direction, app._last_action_played_ms, burst_distance
            )
            if action is None:
                self.reset()
                return False
            plan = action, destinations.get(action, target.position), target.direction
        self.action, self.target, self.direction = plan
        self.area = area
        self.position = self.start = current
        return True

    def plan_showcase(self, app: PetRuntime, *, burst: bool) -> bool:
        area = app._current_screen_area()
        pet = app._pet_size()
        current = clamp_position(app._pet_position(), pet, area)
        left = current.x - area.x
        right = max(0.0, area.x + area.width - pet.width - current.x)
        sides = ((1, right), (-1, left)) if right >= left else ((-1, left), (1, right))
        distance = area.width * 0.60 if burst else min(360, max(200, area.width * 0.225))
        role = ActionRole.BURST_MOVE if burst else ActionRole.MOVE
        for direction, room in sides:
            if room <= 0:
                continue
            action = next((
                definition.action_id
                for definition in self.movement_actions(app, direction, include_burst=burst)
                if definition.role is role
            ), None)
            if action is not None:
                self.action, self.direction, self.area = action, direction, area
                self.target = Point(current.x + direction * min(distance, room), current.y)
                self.position = self.start = current
                return True
        return False

    def advance_horizontal_move(
        self, app: PetRuntime, direction: int, delta_seconds: float, remainder_x: float
    ) -> float:
        current = app._pet_position()
        x = current.x + remainder_x + direction * movement_speed(app) * delta_seconds
        area = self._cached_screen_area(app, current)
        desired = clamp_position(Point(x, current.y), app._pet_size(), area)
        app._move_window(desired)
        # QWidget positions are integral. Carry forward the fraction lost to rounding.
        return desired.x - app._pet_position().x

    def resolve_manual_burst_action(
        self, app: PetRuntime, definition: PetActionDefinition
    ) -> ActionKey:
        area = app._current_screen_area()
        pet = app._pet_size()
        start = clamp_position(
            app._pet_position(), pet, area
        )
        min_x = area.x
        max_x = max(area.x, area.x + area.width - pet.width)
        usable_width = max(0.0, max_x - min_x)
        _, minimum_visible_distance = self._burst_geometry(app, definition, area.width, pet.width)
        requested_room = (
            max_x - start.x if definition.direction > 0 else start.x - min_x
        )
        if (
            requested_room + 0.001 >= minimum_visible_distance
            or usable_width - requested_room <= requested_room
        ):
            return definition.action_id

        if app.catalog.has_form_bursts:
            return app.catalog.bound_burst_for(app._current_form(), -definition.direction) or definition.action_id
        mirror = _explicit_mirror(app.catalog, definition)
        if mirror is not None:
            return mirror
        for candidate in self.movement_actions(app, -definition.direction):
            if (
                candidate.role is ActionRole.BURST_MOVE
                and (candidate.travel_distance_ratio is None) == (definition.travel_distance_ratio is None)
            ):
                return candidate.action_id
        return definition.action_id

    def movement_actions(
        self, app: PetRuntime, direction: int, *, include_burst: bool = True
    ) -> tuple[PetActionDefinition, ...]:
        return app.catalog.movement_actions_for(
            app._current_form(), direction, include_burst=include_burst
        )

    def prepare_manual_burst(self, app: PetRuntime, definition: PetActionDefinition) -> None:
        area = app._current_screen_area()
        self._active_screen_area = area
        pet = app._pet_size()
        start = clamp_position(
            app._pet_position(), pet, area
        )
        distance, _ = self._burst_geometry(app, definition, area.width, pet.width)
        desired = Point(start.x + definition.direction * distance, start.y)
        self.manual_burst_start = start
        self.manual_burst_target = clamp_position(desired, pet, area)

    @staticmethod
    def _burst_geometry(
        app: PetRuntime, definition: PetActionDefinition, area_width: float,
        body_width: float,
    ) -> tuple[float, float]:
        """Return desired travel and the minimum forward room, in scaled desktop pixels."""
        scale = getattr(app, "scale_percent", app._settings.scale_percent) / 100.0
        logical = app.catalog.burst_footprint_width
        footprint = body_width if logical is None else min(body_width, logical * scale)
        if definition.travel_distance_ratio is not None:
            physical_runway = max(0.0, area_width - body_width)
            distance = min(physical_runway, max(0.0, area_width - footprint) * definition.travel_distance_ratio)
        else:
            distance = max(320.0, definition.min_distance) * scale
        return distance, min(distance, max(2.0 * footprint, distance / 4.0))

    def finish_manual_burst(self, app: PetRuntime, *, snap: bool) -> None:
        target = self.manual_burst_target
        cached_area = self._active_screen_area
        self.manual_burst_start = None
        self.manual_burst_target = None
        self._active_screen_area = None
        if snap and target is not None:
            area = cached_area if cached_area is not None else app._current_screen_area()
            app._move_window(clamp_position(target, app._pet_size(), area))

    def advance_manual_burst(
        self, app: PetRuntime, elapsed_ms: int, definition: PetActionDefinition
    ) -> None:
        start = self.manual_burst_start
        target = self.manual_burst_target
        if start is None or target is None:
            return
        progress = self.burst_progress(app, elapsed_ms, definition)
        position = interpolate_position(start, target, progress)
        area = self._cached_screen_area(app)
        app._move_window(clamp_position(position, app._pet_size(), area))

    def travel_position(
        self,
        app: PetRuntime,
        current: Point,
        target: Point,
        area: Rect,
        definition: PetActionDefinition,
        elapsed_ms: int,
        delta_seconds: float,
    ) -> Point:
        # The moving pose may be larger than the idle used to plan the trip.
        # Arrival and final placement must use the same reachable endpoint.
        size = app._pet_size()
        self.target = target = clamp_position(target, size, area)
        if definition.role is ActionRole.BURST_MOVE:
            start = self.start or current
            progress = self.burst_progress(app, elapsed_ms, definition)
            next_position = interpolate_position(start, target, progress)
        else:
            next_position = self.planner.step_toward(
                current, target, movement_speed(app) * delta_seconds
            )
        return clamp_position(next_position, size, area)

    def burst_progress(
        self, app: PetRuntime, elapsed_ms: int, definition: PetActionDefinition
    ) -> float:
        spec = app.catalog.spec(definition.action_id)
        start_ms, end_ms = self.burst_travel_times(spec, definition)
        if end_ms <= start_ms:
            return 1.0
        linear = min(1.0, max(0.0, (elapsed_ms - start_ms) / (end_ms - start_ms)))
        return linear * linear * (3.0 - 2.0 * linear)

    @staticmethod
    def burst_travel_times(spec: AnimationSpec, definition: PetActionDefinition) -> tuple[int, int]:
        start_frame = definition.travel_start_frame or 0
        end_frame = definition.travel_end_frame if definition.travel_end_frame is not None else spec.frame_count - 1
        # The pack contract holds the endpoint from the start of travelEndFrame.
        return spec.frame_start_ms(start_frame), spec.frame_start_ms(end_frame)

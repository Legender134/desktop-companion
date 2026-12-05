from random import Random
import math
from types import SimpleNamespace

import pytest

from app_support import _controller
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet.geometry import Point, Rect, Size, clamp_position
from shiyi_desktop_pet.models import ActionRole, PetActionDefinition
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.wander import WanderPlanner, WanderTarget
from shiyi_desktop_pet.wander_motion import WanderMotion


def test_position_is_clamped_inside_available_geometry():
    area = Rect(100, 50, 1000, 700)
    assert clamp_position(Point(20, 900), Size(192, 208), area) == Point(100, 542)


def test_planner_target_stays_visible_and_direction_matches():
    planner = WanderPlanner(Random(7))
    target = planner.choose_target(Point(500, 300), Size(192, 208), Rect(0, 0, 1200, 800))
    assert 0 <= target.position.x <= 1008
    assert 0 <= target.position.y <= 592
    assert target.direction in (-1, 1)
    assert (target.position.x - 500) * target.direction > 0


def test_step_toward_never_overshoots_target():
    planner = WanderPlanner(Random(7))
    assert planner.step_toward(Point(100, 50), Point(107, 50), 10) == Point(107, 50)


def test_planner_reports_no_direction_when_pet_is_wider_than_area():
    planner = WanderPlanner(Random(7))
    target = planner.choose_target(Point(40, 80), Size(200, 100), Rect(10, 20, 120, 300))
    assert target == WanderTarget(Point(10, 80), 0)


def test_planner_reports_no_direction_at_clamped_zero_horizontal_room():
    planner = WanderPlanner(Random(7))
    target = planner.choose_target(Point(-10, 80), Size(120, 100), Rect(10, 20, 120, 300))
    assert target == WanderTarget(Point(10, 80), 0)


def test_no_motion_path_does_not_consume_random_values():
    class NoRandom:
        def choice(self, values):
            raise AssertionError("no random value should be consumed")

        def uniform(self, start, end):
            raise AssertionError("no random value should be consumed")

    target = WanderPlanner(NoRandom()).choose_target(
        Point(10, 80), Size(120, 100), Rect(10, 20, 120, 300)
    )
    assert target == WanderTarget(Point(10, 80), 0)


def test_clamp_supports_negative_origins_and_oversized_pets():
    area = Rect(-500, -200, 400, 300)
    assert clamp_position(Point(-600, 500), Size(100, 80), area) == Point(-500, 20)
    assert clamp_position(Point(-300, -100), Size(500, 400), area) == Point(-500, -200)


def test_planner_uses_exactly_80_pixels_when_that_is_the_available_room():
    target = WanderPlanner(Random(7)).choose_target(
        Point(0, 0), Size(10, 10), Rect(0, 0, 90, 100)
    )
    assert target.direction == 1
    assert target.position.x == 80


def test_planner_uses_smaller_available_horizontal_motion_when_needed():
    target = WanderPlanner(Random(7)).choose_target(
        Point(0, 0), Size(10, 10), Rect(0, 0, 80, 100)
    )
    assert target.direction == 1
    assert 0 < target.position.x <= 70


def test_sub_80_motion_stays_positive_when_rng_returns_lower_endpoint():
    class LowerEndpointRandom:
        def choice(self, values):
            return values[0]

        def uniform(self, start, end):
            return start

    planner = WanderPlanner(LowerEndpointRandom())
    target = planner.choose_target(Point(0, 0), Size(10, 10), Rect(0, 0, 80, 100))
    assert target.direction == 1
    assert target.position.x > 0
    assert (target.position.x - 0) * target.direction > 0

    fractional_target = planner.choose_target(
        Point(0, 0), Size(10, 10), Rect(0, 0, 10.5, 100)
    )
    assert fractional_target == WanderTarget(Point(0.5, 0), 1)


def test_seeded_planners_produce_identical_target_sequences():
    first = WanderPlanner(Random(17))
    second = WanderPlanner(Random(17))
    args = (Point(500, 300), Size(192, 208), Rect(-100, -50, 1200, 800))
    assert [first.choose_target(*args) for _ in range(3)] == [
        second.choose_target(*args) for _ in range(3)
    ]


def test_step_toward_preserves_current_position_for_non_positive_steps():
    planner = WanderPlanner(Random(7))
    current = Point(100, 50)
    target = Point(107, 54)
    assert planner.step_toward(current, target, 0) == current
    assert planner.step_toward(current, target, -1) == current


def test_step_toward_supports_fractional_vector_steps():
    planner = WanderPlanner(Random(7))
    assert planner.step_toward(Point(0, 0), Point(3, 4), 2.5) == Point(1.5, 2.0)


def test_planner_honors_optional_circular_distance_cap():
    planner = WanderPlanner(Random(7))
    current = Point(500, 300)
    target = planner.choose_target(
        current,
        Size(192, 208),
        Rect(0, 0, 1200, 800),
        max_distance=180,
    )

    distance = math.hypot(
        target.position.x - current.x,
        target.position.y - current.y,
    )
    assert 0 < distance <= 180


def _burst_app(logical_width, scale_percent, area, position):
    actions = {
        "burstLeft": PetActionDefinition(
            "burstLeft", "burstLeft", "Left", 1, role=ActionRole.BURST_MOVE, direction=-1,
            travel_distance_ratio=0.5, min_distance=280, max_vertical_ratio=0.1, cooldown_ms=45_000,
        ),
        "burstRight": PetActionDefinition(
            "burstRight", "burstRight", "Right", 1, role=ActionRole.BURST_MOVE, direction=1,
            travel_distance_ratio=0.5, min_distance=280, max_vertical_ratio=0.1, cooldown_ms=45_000,
        ),
        "moveRight": PetActionDefinition(
            "moveRight", "moveRight", "Move", 19, role=ActionRole.MOVE, direction=1,
        ),
    }

    def movement_actions_for(_form, direction, *, include_burst):
        return tuple(
            action for action in actions.values()
            if action.direction == direction and (include_burst or action.role is ActionRole.MOVE)
        )

    scale = scale_percent / 100
    return SimpleNamespace(
        catalog=SimpleNamespace(
            burst_footprint_width=192,
            definition=actions.__getitem__,
            movement_actions_for=movement_actions_for,
            allows_wander_for=lambda _form: True,
        ),
        _settings=SimpleNamespace(scale_percent=scale_percent),
        _pet_size=lambda: Size(logical_width * scale, 496 * scale),
        _pet_position=lambda: position,
        _current_screen_area=lambda: area,
        _current_form=lambda: "default",
        _now_ms=lambda: 45_000,
        _effective_action_weight=lambda _action, weight: weight,
        _last_action_played_ms={},
        _rng=SimpleNamespace(randint=lambda low, high: high),
    )


@pytest.mark.parametrize("screen_width", [1707, 1920, 2560])
@pytest.mark.parametrize("logical_width", [296, 384], ids=["songyu", "ziling"])
@pytest.mark.parametrize("scale_percent", [75, 100, 125, 150])
def test_ratio_burst_has_no_wide_pet_deadzone(screen_width, logical_width, scale_percent):
    area = Rect(-200, 50, screen_width, 1080)
    app = _burst_app(logical_width, scale_percent, area, Point(0, 0))
    motion = WanderMotion(WanderPlanner(Random(0)))
    pet = app._pet_size()
    runway = screen_width - pet.width
    desired_distance = (screen_width - 192 * scale_percent / 100) / 2
    min_x, max_x = area.x, area.x + runway
    start_y = area.y + (area.height - pet.height) / 2
    normal_target = Point(max_x, area.y + area.height - pet.height)
    for index in range(21):
        start = Point(min_x + index * runway / 20, start_y)
        for direction in (-1, 1):
            plan = motion.choose_ratio_plan(app, start, normal_target, direction, area, {})
            assert plan is not None
            action, target, burst_direction = plan
            forward, backward = max_x - start.x, start.x - min_x
            if direction < 0:
                forward, backward = backward, forward
            expected_direction = direction if forward >= min(desired_distance, backward) else -direction
            assert burst_direction == expected_direction
            assert action == ("burstRight" if expected_direction > 0 else "burstLeft")
            dx = (target.x - start.x) * burst_direction
            assert dx == pytest.approx(min(desired_distance, max(forward, backward)))
            assert dx >= 280
            assert min_x <= target.x <= max_x
            assert target.y == pytest.approx(start_y + (area.height - pet.height) * 0.1)


def test_shortened_ratio_burst_checks_each_directions_cooldown():
    area = Rect(0, 0, 1707, 1080)
    app = _burst_app(384, 100, area, Point(0, 0))
    motion = WanderMotion(WanderPlanner(Random(0)))
    start = Point((area.width - app._pet_size().width) / 2, 200)
    target = Point(start.x + 10, start.y)

    assert motion.choose_ratio_plan(app, start, target, 1, area, {"burstRight": 1}) == (
        "burstLeft", Point(0, 200), -1,
    )
    assert motion.choose_ratio_plan(app, start, target, 1, area, {"burstRight": 0}) == (
        "burstRight", Point(1323, 200), 1,
    )
    assert motion.choose_ratio_plan(
        app, start, target, 1, area, {"burstRight": 1, "burstLeft": 1}
    ) is None


def test_wander_does_not_reselect_a_ratio_burst_with_insufficient_horizontal_runway(monkeypatch):
    area = Rect(0, 0, 624, 1080)
    start = Point(120, 0)
    target = Point(239, 500)
    app = _burst_app(384, 100, area, start)
    motion = WanderMotion(WanderPlanner(Random(0)))
    app._choose_ratio_wander_plan = lambda *args, **kwargs: motion.choose_ratio_plan(app, *args, {}, **kwargs)
    monkeypatch.setattr(motion.planner, "choose_target", lambda *args, **kwargs: WanderTarget(target, 1))

    assert motion.plan(app, None)
    assert motion.action == "moveRight"
    assert motion.target == target


@pytest.mark.parametrize(("screen_width", "right_room", "expected_dx", "left_on_cooldown"), [
    (1720, 500, 334, False),
    (1720, 330, 330, True),
    (1120, 500, None, False),
])
def test_quiet_wander_caps_actual_burst_displacement(
    qapp, monkeypatch, screen_width, right_room, expected_dx, left_on_cooldown,
):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="nangongwan", wander_enabled=True, wander_intensity="quiet", gaze_enabled=False,
    ))
    area = Rect(0, 0, screen_width, 1080)
    pet = Size(384, 496)
    start = Point(area.width - pet.width - right_room, 280)
    target = Point(start.x + 100, start.y + 100)
    monkeypatch.setattr(app, "_current_screen_area", lambda: area)
    monkeypatch.setattr(app, "_pet_size", lambda: pet)
    monkeypatch.setattr(app, "_pet_position", lambda: start)
    monkeypatch.setattr(app, "_now_ms", lambda: 45_000)
    monkeypatch.setattr(app.catalog, "burst_footprint_width", 192)
    monkeypatch.setattr(app._rng, "randint", lambda low, high: high)
    monkeypatch.setattr(app.wander_planner, "choose_target", lambda *args, **kwargs: WanderTarget(target, 1))
    if left_on_cooldown:
        app._last_action_played_ms["burstLeft"] = 44_999
    try:
        app.begin_wander()
        endpoint = app.wander_target
        distance_cap = (area.width - pet.width) * 0.25
        assert endpoint is not None
        assert math.hypot(endpoint.x - start.x, endpoint.y - start.y) <= distance_cap + 1e-6
        if expected_dx is None:
            assert app._motion.action == "moveRight"
            assert endpoint == target
        else:
            assert app._motion.action == "burstRight"
            assert endpoint.x - start.x == expected_dx
            expected_dy = math.sqrt(distance_cap**2 - expected_dx**2)
            assert endpoint.y - start.y == pytest.approx(expected_dy)
    finally:
        app.shutdown()


@pytest.mark.parametrize(("dx", "other_burst", "expected_action", "expected_y"), [
    (300, False, "dashRight", 160),
    (200, False, "walkRight", 580),
    (200, True, "uncappedDashRight", 580),
])
def test_nonratio_burst_uses_capped_vertical_displacement_to_check_min_distance(
    qapp, tmp_path, monkeypatch, dx, other_burst, expected_action, expected_y,
):
    manifest = dynamic_manifest()
    actions = manifest["actions"]
    dash = actions.pop("dashRight")
    del dash["travelDistanceRatio"]
    del actions["dashLeft"]["travelDistanceRatio"]
    if other_burst:
        uncapped = {**dash, "label": "Uncapped dash"}
        del uncapped["maxVerticalRatio"]
        actions["uncappedDashRight"] = uncapped
    actions["dashRight"] = dash
    pack_dir = write_manifest(tmp_path, manifest)
    write_fixture_atlases(pack_dir, manifest)
    app, *_ = _controller(
        qapp, pet_registry=PetRegistry(tmp_path, None), settings=AppSettings(
            pet_id="dynamicPet", wander_enabled=True, gaze_enabled=False,
        ),
    )
    area = Rect(-100, 0, 1200, 808)
    start, target = Point(270, 100), Point(270 + dx, 580)
    monkeypatch.setattr(app, "_current_screen_area", lambda: area)
    monkeypatch.setattr(app, "_pet_position", lambda: start)
    monkeypatch.setattr(app._rng, "randint", lambda low, high: high)
    monkeypatch.setattr(app.wander_planner, "choose_target", lambda *args, **kwargs: WanderTarget(target, 1))
    try:
        definition = app.catalog.definition("dashRight")
        assert definition.travel_distance_ratio is None
        assert definition.max_vertical_ratio == 0.1
        app.begin_wander()
        assert app._motion.action == expected_action
        assert app.wander_target == Point(target.x, expected_y)
    finally:
        app.shutdown()

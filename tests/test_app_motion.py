from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect, Size
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.wander import WanderTarget

from app_support import _controller, _dynamic_catalog
from multiform_app_support import _multiform_controller


@pytest.mark.parametrize("source", ["live", "host_instance", "host_class", "pet_instance", "pet_class"])
def test_motion_clock_excludes_early_pose_nudge_and_preserves_sub_ms(qapp, monkeypatch, source):
    app, *_ = _controller(qapp, settings=AppSettings(wander_enabled=True, gaze_enabled=False),
                          catalog_factory=_dynamic_catalog)
    pet = app.primary_instance
    now_ns = 1_000_000_000
    clock = SimpleNamespace(elapsed=lambda: now_ns // 1_000_000, nsecsElapsed=Mock(side_effect=lambda: now_ns))
    monkeypatch.setattr(app, "_clock", clock)
    owner = pet if source.startswith("pet_") else app
    if source.endswith("instance"):
        monkeypatch.setattr(owner, "_now_ms", lambda: now_ns // 1_000_000)
    elif source.endswith("class"):
        monkeypatch.setattr(type(owner), "_now_ms", lambda self: now_ns // 1_000_000)
    samples = []
    try:
        pet._motion.target = Point(400, 100)
        pet._playback.last_tick_ms = 1000
        monkeypatch.setattr(pet._playback, "advance_wander",
                            lambda runtime, pose, delta: samples.append((pose, delta)))
        for i in range(1, 5):
            now_ns += 6_250_000
            if source != "live":
                assert pet._motion_time_ms() == float(clock.elapsed())
            pet._motion_deadline = None
            pet._animation_deadline = clock.elapsed() + (i == 1)
            pet._animation_tick()
        assert [pose for pose, _ in samples] == [1007, 1012, 1018, 1025]
        deltas = [dt for _, dt in samples]
        assert deltas == pytest.approx([0.00625] * 4 if source == "live" else [0.006, 0.006, 0.006, 0.007])
        assert pet._playback.last_tick_ms == 1025
        if source != "live":
            clock.nsecsElapsed.assert_not_called()
    finally:
        app.shutdown()


def test_motion_rollover_samples_once_and_never_reintegrates_elapsed_time(qapp, monkeypatch):
    app, *_ = _controller(qapp, settings=AppSettings(wander_enabled=True, gaze_enabled=False),
                          catalog_factory=_dynamic_catalog)
    pet = app.primary_instance
    clock = SimpleNamespace(elapsed=Mock(return_value=99), nsecsElapsed=Mock(side_effect=[100_000_000, 100_250_000]))
    deltas = []
    try:
        pet._motion.target = Point(400, 100)
        pet._playback.last_tick_ms = 99.75
        monkeypatch.setattr(pet._playback, "advance_wander", lambda runtime, pose, dt: deltas.append(dt))
        with monkeypatch.context() as patch:
            patch.setattr(app, "_clock", clock)
            first = pet._motion_time_ms()
            second = pet._motion_time_ms()
        assert (first, second) == (100.0, 100.25)
        clock.elapsed.assert_not_called()
        assert clock.nsecsElapsed.call_count == 2
        for sample in (first, 99.0, second):
            pet._playback.tick(pet, int(sample), motion_ms=sample)
            assert pet._playback.last_tick_ms == max(first, sample)
        assert deltas == pytest.approx([0.00025, 0, 0.00025])
    finally:
        app.shutdown()


def test_manual_move_keeps_fractional_start_and_unadjusted_time(qapp, monkeypatch):
    app, *_ = _controller(qapp, settings=AppSettings(scale_percent=100, gaze_enabled=False),
                          catalog_factory=_dynamic_catalog)
    now_ns = 1_000_750_000
    clock = SimpleNamespace(elapsed=lambda: now_ns // 1_000_000, nsecsElapsed=lambda: now_ns)
    monkeypatch.setattr(app, "_clock", clock)
    app._current_screen_area = lambda: Rect(0, 0, 1800, 900)
    try:
        app._move_window(Point(400, 100))
        app.trigger_action("moveRight")
        assert app.timeline.started_ms == 1000
        for step in range(1, 5):
            now_ns += 6_250_000
            app._animation_deadline = clock.elapsed() + 1
            app._animation_tick()
            assert app._playback._move_elapsed_ms == pytest.approx(step * 6.25)
            assert app.window._exact_origin.x() == pytest.approx(400 + step * 0.75)
        app._begin_drag()
        app._finish_drag(QPoint(404, 100))
        assert app.window._exact_origin is None
    finally:
        app.shutdown()


@pytest.mark.parametrize(("action", "direction", "speed", "px_per_second"), [
    ("moveRight", 1, "slow", 75), ("moveLeft", -1, "fast", 180),
])
def test_manual_move_advances_between_sprite_frames_and_stops_on_drag(
    qapp, action, direction, speed, px_per_second,
):
    settings = AppSettings(movement_speed=speed, scale_percent=75, gaze_enabled=False)
    app, *_ = _controller(qapp, settings=settings, catalog_factory=_dynamic_catalog)
    clock = [1000]
    app._now_ms = lambda: clock[0]
    app._current_screen_area = lambda: Rect(-200, 0, 1800, 900)
    try:
        app._move_window(Point(400, 100))
        app.trigger_action(action)
        for elapsed in (0, 16, 32, 48, 64):
            clock[0] = 1000 + elapsed
            app._animation_tick()
            assert app.window.current_frame.identity == app.catalog.rendered_frame(action, 0).identity
            expected = 400 + direction * px_per_second * 0.75 * elapsed / 1000
            assert app._pet_position().x == pytest.approx(expected, abs=0.5)
        app._begin_drag()
        stopped = app._pet_position()
        clock[0] += 300
        app._animation_tick()
        assert app._pet_position() == stopped

        app._finish_drag(QPoint(400, 100))
        edge = -200 if direction < 0 else 1600 - app._pet_size().width
        app._move_window(Point(edge - direction, 100))
        app.trigger_action(action)
        clock[0] += 64
        app._animation_tick()
        assert app._pet_position().x == edge
    finally:
        app.shutdown()


@pytest.mark.parametrize(("cell", "footprint", "travel", "margin"), [
    (192, None, 1001, 384), (384, None, 905, 768), (384, 192, 1001, 384),
])
def test_burst_footprint_controls_distance_and_reversal_at_2194px(
    qapp, monkeypatch, cell, footprint, travel, margin,
):
    app, *_ = _controller(qapp, settings=AppSettings(pet_id="nangongwan"))
    area = Rect(0, 0, 2194, 1186)
    monkeypatch.setattr(app, "_current_screen_area", lambda: area)
    monkeypatch.setattr(app, "_pet_size", lambda: Size(cell, 496))
    monkeypatch.setattr(app.catalog, "burst_footprint_width", footprint)
    monkeypatch.setattr(app._rng, "randint", lambda low, high: high)
    try:
        app._move_window(Point(100, 200))
        plan = app._choose_ratio_wander_plan(Point(100, 200), Point(1700, 200), 1, area)
        assert plan == ("burstRight", Point(100 + travel, 200), 1)
        app.trigger_action("burstRight")
        assert app._manual_burst_target == Point(100 + travel, 200)
        for room, expected in ((margin, "burstRight"), (margin - 1, "burstLeft")):
            app._move_window(Point(area.width - cell - room, 200))
            app.trigger_action("burstRight")
            assert app.current_action == expected
            assert 0 <= app._manual_burst_target.x <= area.width - cell
    finally:
        app.shutdown()


def test_direction_zero_does_not_start_wander_running_action(qapp, monkeypatch):
    settings = replace(AppSettings(), wander_enabled=True)
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.start(startup=True)

    current = Point(controller.window.x(), controller.window.y())
    monkeypatch.setattr(
        controller.wander_planner,
        "choose_target",
        lambda *args, **kwargs: __import__("shiyi_desktop_pet.wander", fromlist=["WanderTarget"]).WanderTarget(
            current, 0
        ),
    )
    controller.begin_wander()

    assert controller.wander_target is None
    assert controller.current_action == ActionId.IDLE
    controller.shutdown()


def test_wander_intensity_controls_schedule_delay(qapp):
    settings = replace(
        AppSettings(),
        wander_enabled=True,
        wander_intensity="quiet",
    )
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.start(startup=True)
    controller.wander_timer.stop()

    controller._schedule_wander()
    assert 8_000 <= controller.wander_timer.interval() <= 18_000

    controller.dispatch_menu(MenuCommand("wander_intensity", "active"))
    assert controller.settings.wander_intensity == "active"
    assert 1_000 <= controller.wander_timer.interval() <= 3_000
    controller.shutdown()


def test_controller_advances_manual_run_wander_gaze_and_drag(qapp, monkeypatch):
    settings = replace(AppSettings(), wander_enabled=True)
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.start(startup=True)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.wander_timer.stop()

    controller._move_window(Point(100, 100))
    starting_x = controller.window.x()
    controller.trigger_action(ActionId.RUN_RIGHT)
    controller.timeline.started_ms = 0
    controller._advance_manual(100)
    assert controller.window.x() >= starting_x
    controller._advance_manual(10_000)
    assert controller.behavior.mode is BehaviorMode.WANDER

    current = Point(float(controller.window.x()), float(controller.window.y()))
    target = Point(current.x + 40, current.y)
    monkeypatch.setattr(
        controller.wander_planner,
        "choose_target",
        lambda *args, **kwargs: WanderTarget(target, 1),
    )
    controller.begin_wander()
    assert controller.current_action == ActionId.RUN_RIGHT
    before = controller.window.x()
    controller._advance_wander(controller._now_ms() + 100, 0.1)
    assert controller.window.x() > before

    controller._wander_target = Point(
        float(controller.window.x()), float(controller.window.y())
    )
    controller._advance_wander(controller._now_ms() + 200, 0.1)
    assert controller.wander_target is None

    controller.behavior.set_wander_enabled(False)
    controller._gaze_tick()
    controller._render_base(controller._now_ms())

    controller._begin_drag()
    assert controller.behavior.mode is BehaviorMode.DRAGGING
    controller._animation_tick()
    controller._drag_to(QPoint(controller.window.x() + 5, controller.window.y() + 5))
    controller._finish_drag(QPoint(10_000, 10_000))
    assert controller.behavior.mode is not BehaviorMode.DRAGGING

    controller.window.move(10_000, 10_000)
    controller._recover_window_visibility()
    assert controller.window.x() < 10_000
    assert isinstance(controller.hover_snapshot.hit_test(), bool)
    controller.shutdown()
    controller.shutdown()


def test_screen_recovery_cancels_stale_negative_monitor_wander(qapp):
    settings = replace(AppSettings(), wander_enabled=True)
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.start(startup=True)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.wander_timer.stop()

    def seed_stale_wander():
        controller._wander_target = Point(-1_100, -50)
        controller._wander_direction = -1
        controller._wander_area = Rect(-1_280, -100, 1_280, 984)
        controller.timeline.start(ActionId.RUN_LEFT, controller._now_ms())

    seed_stale_wander()
    controller._recover_window_visibility()
    assert controller.wander_target is None
    assert controller._wander_direction == 0
    assert controller._wander_area is None

    seed_stale_wander()
    controller._screen_removed(object())
    qapp.processEvents()
    assert controller.wander_target is None
    before = QPoint(controller.window.pos())
    controller._animation_tick()
    assert controller.window.pos() == before

    area = controller._current_screen_area()
    assert area.x <= controller.window.x() <= area.x + area.width - controller.window.width()
    assert area.y <= controller.window.y() <= area.y + area.height - controller.window.height()
    controller.shutdown()


def test_position_commands_interrupt_wander_and_gaze_setting_preserves_it(qapp):
    settings = replace(AppSettings(), wander_enabled=True)
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.start(startup=True)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()

    def start_wandering():
        controller.wander_timer.stop()
        controller._wander_target = Point(-1_100, -50)
        controller._wander_direction = -1
        controller._wander_area = Rect(-1_280, -100, 1_280, 984)
        controller.timeline.start(ActionId.RUN_LEFT, controller._now_ms())

    def assert_interrupts(command):
        start_wandering()
        controller.dispatch_menu(command)
        assert controller.wander_target is None
        assert controller._wander_direction == 0
        assert controller._wander_area is None
        after_command = QPoint(controller.window.pos())
        controller._animation_tick()
        assert controller.window.pos() == after_command

    assert_interrupts(MenuCommand("center"))
    assert_interrupts(MenuCommand("scale", 125))
    assert controller.settings.wander_enabled is True
    assert controller.wander_timer.isActive()
    start_wandering()
    controller.dispatch_menu(MenuCommand("toggle", False, "gaze_enabled"))
    assert controller.settings.gaze_enabled is False
    assert controller.wander_target == Point(-1_100, -50)
    assert controller._wander_direction == -1
    assert controller.timeline.action == ActionId.RUN_LEFT
    controller.shutdown()


def test_gaze_off_broadcast_repairs_only_missing_wander_timers(qapp, monkeypatch):
    app, *_ = _controller(qapp, settings=AppSettings(wander_enabled=True, gaze_enabled=True))
    try:
        app.start()
        first = app.primary_instance
        second = app.add_instance_for_testing("p_a2")
        third = app.add_instance_for_testing("p_a3")
        now = [100]
        app._now_ms = lambda: now[0]
        for pet in (first, second, third):
            pet._rng.seed(5)
            pet.playback.gaze_tick(pet, QPoint(900, 100), lambda *a, **kw: 0.0)
            assert pet.behavior.mode is BehaviorMode.GAZE and not pet.wander_timer.isActive()
        third.behavior.request_gaze(None)
        third.wander_timer.start(3210)
        previous = third.wander_timer.timerId(), third._rng.getstate()
        app.dispatch_menu(MenuCommand("toggle", False, "gaze_enabled", instance_id=first.instance_id))
        assert all(p.wander_timer.isActive() for p in (first, second, third))
        assert (third.wander_timer.timerId(), third._rng.getstate()) == previous
        active = [(p.wander_timer.timerId(), p._rng.getstate()) for p in (first, second, third)]
        app.dispatch_menu(MenuCommand("toggle", False, "gaze_enabled", instance_id=third.instance_id))
        assert active == [(p.wander_timer.timerId(), p._rng.getstate()) for p in (first, second, third)]
        second._current_screen_area = lambda: Rect(0, 0, 1400, 800)
        second._move_window(Point(50, 50))
        target = Point(160, 50)
        monkeypatch.setattr(second.wander_planner, "choose_target", lambda *a, **kw: WanderTarget(target, 1))
        now[0] += second.wander_timer.interval()
        second.wander_timer.stop()
        second._wander_timeout()
        assert second.wander_target == target
        second._restore_behavior_timers()
        assert second.wander_target == target and not second.wander_timer.isActive()
    finally:
        app.shutdown()


def test_dynamic_burst_move_is_rare_distance_gated_cooled_down_and_interpolated(qapp):
    class PickLast:
        @staticmethod
        def randint(lower, upper):
            del lower
            return upper

        @staticmethod
        def random():
            return 1.0

    settings = replace(AppSettings(), wander_enabled=True)
    controller, _, _, _, _ = _controller(
        qapp, settings=settings, catalog_factory=_dynamic_catalog
    )
    try:
        controller._rng = PickLast()
        controller._now_ms = lambda: 100_000

        assert controller._choose_wander_action(-1, 200) == "moveLeft"
        assert controller._choose_wander_action(-1, 400) == "dashLeft"
        controller._last_action_played_ms["dashLeft"] = 99_999
        assert controller._choose_wander_action(-1, 400) == "moveLeft"

        controller._last_action_played_ms.clear()
        start = Point(float(controller.window.x()), float(controller.window.y()))
        target = Point(start.x - 300, start.y)
        area = controller._current_screen_area()
        controller._wander_target = target
        controller._wander_direction = -1
        controller._wander_area = area
        controller._wander_action = "dashLeft"
        controller._wander_start = start
        controller.timeline.start("dashLeft", 0)

        controller._advance_wander(100, 0.1)
        assert controller.wander_target == target
        assert controller.window.x() == round(start.x)

        controller._advance_wander(405, 0.1)
        assert target.x < controller.window.x() < start.x

        controller._advance_wander(540, 0.1)
        assert controller.window.x() == round(target.x)
        assert controller.wander_target == target

        controller._advance_wander(720, 0.1)
        assert controller.wander_target is None
        assert controller.window.x() == round(target.x)
        assert controller.current_action == "rest"
    finally:
        controller.shutdown()


@pytest.mark.parametrize(
    ("pet_id", "catalog_factory", "right_action", "left_action"),
    (
        ("shiyi", _dynamic_catalog, "dashRight", "dashLeft"),
        ("nangongwan", None, "burstRight", "burstLeft"),
    ),
)
def test_ratio_burst_moves_half_screen_inward_and_manual_edge_action_reverses(
    qapp, pet_id, catalog_factory, right_action, left_action
):
    class PickBurst:
        @staticmethod
        def randint(lower, upper):
            del lower
            return upper

    settings = AppSettings(pet_id=pet_id, wander_enabled=True)
    controller, _, _, _, _ = _controller(
        qapp, settings=settings, catalog_factory=catalog_factory
    )
    try:
        controller._rng = PickBurst()
        controller._now_ms = lambda: 100_000
        area = controller._current_screen_area()
        pet = controller._pet_size()
        max_x = area.x + area.width - pet.width
        max_y = area.y + area.height - pet.height
        controller.window.move(round(max_x), round((area.y + max_y) / 2))
        current = Point(float(controller.window.x()), float(controller.window.y()))
        normal_target = Point(max_x, max_y)

        plan = controller._choose_ratio_wander_plan(
            current, normal_target, 1, area
        )

        assert plan is not None
        action, target, direction = plan
        assert action == left_action
        assert direction == -1
        usable_width = area.width - pet.width
        assert target.x == pytest.approx(current.x - usable_width * 0.5)
        assert abs(target.y - current.y) <= (area.height - pet.height) * 0.1
        assert area.x <= target.x <= max_x
        assert area.y <= target.y <= max_y

        controller.trigger_action(right_action)
        assert controller.current_action == left_action
        assert controller._manual_burst_target is not None
        assert controller._manual_burst_target.x == pytest.approx(
            current.x - usable_width * 0.5
        )
    finally:
        controller.shutdown()


def test_wander_selection_uses_only_current_form_movement(qapp, tmp_path):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("ritual")
        now[0] = 100
        controller._advance_manual(now[0])
        now[0] = 200
        controller._advance_manual(now[0])
        now[0] = 250
        controller._advance_manual(now[0])
        assert controller._current_form() == "whiteFox"

        assert controller._choose_wander_action(1, 100) == "foxRight"
    finally:
        controller.shutdown()

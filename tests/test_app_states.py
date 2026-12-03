from dataclasses import replace
from random import Random

import pytest
from PySide6.QtCore import QPoint

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import AnimationSpec
from shiyi_desktop_pet.playback_coordinator import _configured_action_duration_ms
from shiyi_desktop_pet.settings import AppSettings

from app_support import _controller, _progressive_catalog


def test_progressive_transformation_enters_cycles_without_repeating_and_forces_exit(qapp):
    settings = replace(AppSettings(), gaze_enabled=False)
    controller, _, _, _, _ = _controller(
        qapp, settings=settings, catalog_factory=_progressive_catalog
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    now = [0]
    controller._now_ms = lambda: now[0]

    controller.trigger_action("rooftopEnter")
    assert controller.multiform.current_transformation.key == "moonlitRooftop"
    assert controller.multiform.current_form == "default"
    assert controller.current_action == "rooftopEnter"

    now[0] = 300
    controller._advance_manual(now[0])
    first_resident = controller.current_action
    assert controller.multiform.current_form == "moonlitRooftop"
    assert first_resident in {"rooftopIdle", "rooftopMoon"}

    now[0] = 600
    controller._advance_manual(now[0])
    assert controller.current_action in {"rooftopIdle", "rooftopMoon"}
    assert controller.current_action != first_resident
    assert controller.multiform.current_form == "moonlitRooftop"

    controller.timeline.started_ms = 90000
    now[0] = 90300
    controller._advance_manual(now[0])
    assert controller.current_action == "rooftopExit"

    now[0] = 90600
    controller._advance_manual(now[0])
    assert controller.multiform.current_transformation is None
    assert controller.current_action == controller.catalog.idle_action
    controller.shutdown()


@pytest.mark.parametrize(
    ("spec", "expected_ms"),
    (
        (AnimationSpec(row=0, frame_count=3, frame_ms=100, loops=2), 600),
        (
            AnimationSpec(
                row=0,
                frame_count=3,
                frame_ms=50,
                loops=3,
                hold_ms=40,
                frame_durations=(50, 100, 150),
            ),
            940,
        ),
    ),
)
def test_configured_action_duration_includes_frames_repeats_and_hold(
    spec, expected_ms
):
    assert _configured_action_duration_ms(spec) == expected_ms


def test_progressive_transformation_exits_before_starting_resident_action_that_would_cross_maximum(
    qapp,
):
    controller, _, _, _, _ = _controller(
        qapp,
        settings=replace(AppSettings(), gaze_enabled=False),
        catalog_factory=lambda: _progressive_catalog(
            max_duration_ms=60_000,
            exit_chance_after_min=0,
            exit_chance_after_ramp=0,
        ),
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    now = [0]
    controller._now_ms = lambda: now[0]

    controller.trigger_action("rooftopEnter")
    now[0] = 300
    controller._advance_manual(now[0])

    controller.timeline.started_ms = 59_850
    now[0] = 60_150
    controller._advance_manual(now[0])

    assert controller.current_action == "rooftopExit"
    controller.shutdown()


@pytest.mark.parametrize(
    ("animation_speed", "enter_duration_ms", "resident_duration_ms", "expected_phase"),
    (
        ("slow", 375, 375, "exit"),
        ("normal", 300, 300, "resident"),
        ("fast", 225, 225, "resident"),
    ),
)
def test_progressive_transformation_hard_max_uses_wall_clock_animation_speed(
    qapp,
    animation_speed,
    enter_duration_ms,
    resident_duration_ms,
    expected_phase,
):
    controller, _, _, _, _ = _controller(
        qapp,
        settings=replace(
            AppSettings(),
            animation_speed=animation_speed,
            gaze_enabled=False,
        ),
        catalog_factory=lambda: _progressive_catalog(
            max_duration_ms=60_000,
            exit_chance_after_min=0,
            exit_chance_after_ramp=0,
        ),
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    now = [0]
    controller._now_ms = lambda: now[0]

    controller.trigger_action("rooftopEnter")
    now[0] = enter_duration_ms
    controller._advance_manual(now[0])

    now[0] = enter_duration_ms + 59_700
    controller.timeline.started_ms = now[0] - resident_duration_ms
    controller._advance_manual(now[0])

    if expected_phase == "exit":
        assert controller.current_action == "rooftopExit"
    else:
        assert controller.current_action in {"rooftopIdle", "rooftopMoon"}
    controller.shutdown()


@pytest.mark.parametrize(
    ("resident_elapsed_ms", "expected_phase"),
    (
        (59_772, "resident"),
        (59_773, "exit"),
    ),
)
def test_progressive_transformation_fast_fractional_duration_rounds_up_at_hard_max(
    qapp, monkeypatch, resident_elapsed_ms, expected_phase
):
    controller, _, _, _, _ = _controller(
        qapp,
        settings=replace(
            AppSettings(),
            animation_speed="fast",
            gaze_enabled=False,
        ),
        catalog_factory=lambda: _progressive_catalog(
            max_duration_ms=60_000,
            exit_chance_after_min=0,
            exit_chance_after_ramp=0,
        ),
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    now = [0]
    controller._now_ms = lambda: now[0]

    controller.trigger_action("rooftopEnter")
    now[0] = 225
    controller._advance_manual(now[0])
    current_resident = controller.current_action
    next_resident = (
        "rooftopMoon" if current_resident == "rooftopIdle" else "rooftopIdle"
    )
    original_spec = controller.catalog.spec
    fractional_spec = replace(
        original_spec(next_resident),
        frame_count=1,
        frame_ms=303,
        frame_durations=None,
    )
    monkeypatch.setattr(
        controller.catalog,
        "spec",
        lambda action: fractional_spec if action == next_resident else original_spec(action),
    )

    now[0] = 225 + resident_elapsed_ms
    controller.timeline.started_ms = now[0] - 225
    controller._advance_manual(now[0])

    assert controller.current_action == (
        "rooftopExit" if expected_phase == "exit" else next_resident
    )
    controller.shutdown()


@pytest.mark.parametrize(
    "exit_command",
    (MenuCommand("action", "rooftopEnter"), MenuCommand("transformation", "moonlitRooftop")),
)
def test_progressive_transformation_menu_requests_natural_exit_after_current_clip(qapp, exit_command):
    controller, _, _, _, _ = _controller(
        qapp,
        settings=replace(AppSettings(), gaze_enabled=False),
        catalog_factory=_progressive_catalog,
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    now = [0]
    controller._now_ms = lambda: now[0]

    controller.dispatch_menu(MenuCommand("action", "rooftopEnter"))
    now[0] = 300
    controller._advance_manual(now[0])
    resident = controller.current_action

    assert ("结束月下屋檐", "rooftopEnter") in controller._action_menu_items()
    controller.dispatch_menu(exit_command)
    assert controller.multiform.exit_requested
    assert controller.current_action == resident
    assert ("正在结束月下屋檐", "rooftopEnter") in controller._action_menu_items()

    now[0] = 600
    controller._advance_manual(now[0])
    assert controller.current_action == "rooftopExit"
    now[0] = 900
    controller._advance_manual(now[0])
    assert controller.multiform.current_transformation is None
    controller.shutdown()


def test_drag_and_pet_switch_cancel_transformation_without_scene_residue(qapp):
    controller, _, _, _, _ = _controller(
        qapp,
        settings=replace(AppSettings(), gaze_enabled=False),
        catalog_factory=_progressive_catalog,
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()

    controller.trigger_action("rooftopEnter")
    controller._begin_drag()
    assert controller.multiform.current_transformation is None
    assert controller.behavior.mode is BehaviorMode.DRAGGING
    assert controller.behavior.current_action is None
    controller._finish_drag(QPoint(controller.window.x(), controller.window.y()))

    controller.trigger_action("rooftopEnter")
    controller._switch_pet("shiyi", force=True)
    assert controller.multiform.current_transformation is None
    assert controller.catalog.pet_id == "shiyi"
    assert controller.current_action == controller.catalog.idle_action
    controller.shutdown()


def test_moonlit_rooftop_manual_start_ignores_cooldown_and_can_exit(qapp):
    class PickLast:
        @staticmethod
        def randint(lower, upper):
            del lower
            return upper

    settings = replace(AppSettings(), pet_id="nangongwan", gaze_enabled=False)
    controller, _, _, _, _ = _controller(
        qapp,
        settings=settings,
        rng=PickLast(),
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    now = [200_000]
    controller._now_ms = lambda: now[0]

    controller._last_action_played_ms.clear()
    assert controller._choose_random_action() == "moonlitChestnut"
    controller._last_action_played_ms["moonlitChestnut"] = now[0]
    assert controller._choose_random_action() != "moonlitChestnut"

    controller.dispatch_menu(MenuCommand("action", "moonlitChestnut"))
    assert controller.current_action == "moonlitChestnut"
    assert controller.multiform.current_transformation.key == "moonlitRooftop"
    assert controller._last_action_played_ms["moonlitChestnut"] == now[0]

    now[0] += 2460
    controller._advance_manual(now[0])
    assert controller.current_action == "rooftopCranes"

    controller.dispatch_menu(MenuCommand("action", "moonlitChestnut"))
    assert controller.multiform.exit_requested
    now[0] += 2400
    controller._advance_manual(now[0])
    assert controller.current_action == "rooftopExit"
    now[0] += 2460
    controller._advance_manual(now[0])
    assert controller.current_action == controller.catalog.idle_action
    assert controller.multiform.current_transformation is None
    controller.shutdown()



def _finish_current_clip(controller, clock, *, at_ms=None):
    duration = _configured_action_duration_ms(controller.catalog.spec(controller.current_action))
    if at_ms is not None:
        controller.timeline.started_ms = at_ms - duration
    clock[0] = controller.timeline.started_ms + duration
    controller._advance_manual(clock[0])


def test_bundled_progressive_form_resumes_the_exit_curve_after_reenabling(qapp):
    exit_roll = 20

    class FixedRoll:
        @staticmethod
        def randint(lower, upper):
            return exit_roll if (lower, upper) == (1, 100) else lower

    controller, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="nangongwan", gaze_enabled=False, wander_enabled=True,
            auto_form_switch_enabled=False, sound_enabled=False,
        ),
        rng=FixedRoll(),
    )
    clock = [0]
    controller._now_ms = lambda: clock[0]
    try:
        controller.dispatch_menu(MenuCommand("action", "moonlitChestnut"))
        _finish_current_clip(controller, clock)
        entered_at = clock[0]
        transformation = controller.multiform.current_transformation
        assert transformation.key == "moonlitRooftop"
        assert controller.multiform.current_form == transformation.to_form
        assert controller.multiform.busy
        assert not controller.catalog.allows_wander_for(transformation.to_form)
        assert "观察方向" not in controller.menu_controller.flattened_labels()
        controller.begin_wander()
        assert controller.wander_target is None

        resident = controller.current_action
        controller.dispatch_menu(MenuCommand("toggle", True, "auto_form_switch_enabled"))
        assert controller.current_action == resident
        _finish_current_clip(controller, clock)
        assert controller.current_action not in {resident, transformation.exit_action}

        assert transformation.exit_chance_after_min < exit_roll <= transformation.exit_chance_after_ramp
        resident = controller.current_action
        _finish_current_clip(controller, clock, at_ms=entered_at + transformation.min_duration_ms)
        assert controller.current_action not in {resident, transformation.exit_action}
        _finish_current_clip(
            controller, clock,
            at_ms=entered_at + transformation.min_duration_ms + transformation.ramp_duration_ms,
        )
        assert controller.current_action == transformation.exit_action
        assert controller.multiform.current_form == transformation.to_form
        _finish_current_clip(controller, clock)
        assert controller.multiform.current_form == controller.catalog.default_form
        assert controller.wander_timer.isActive()
    finally:
        controller.shutdown()


@pytest.mark.parametrize("restore_manually", (False, True))
def test_bundled_progressive_form_keeps_residents_past_maximum(qapp, restore_manually):
    controller, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="nangongwan", gaze_enabled=False, wander_enabled=True, sound_enabled=False,
        ),
    )
    clock = [0]
    controller._now_ms = lambda: clock[0]
    try:
        controller.dispatch_menu(MenuCommand("action", "moonlitChestnut"))
        _finish_current_clip(controller, clock)
        transformation = controller.multiform.current_transformation
        assert transformation.key == "moonlitRooftop"
        assert controller.multiform.current_form == transformation.to_form
        resident = controller.current_action
        controller.dispatch_menu(MenuCommand("toggle", False, "auto_form_switch_enabled"))
        for elapsed_past_limit in (20_000, 40_000):
            _finish_current_clip(
                controller, clock,
                at_ms=transformation.max_duration_ms + elapsed_past_limit,
            )
            assert controller.current_action not in {resident, transformation.exit_action}
            assert controller.multiform.current_form == transformation.to_form
            assert not controller.wander_timer.isActive()
            resident = controller.current_action

        if restore_manually:
            controller.dispatch_menu(MenuCommand("restore_form"))
        else:
            controller.dispatch_menu(MenuCommand("toggle", True, "auto_form_switch_enabled"))
        assert controller.current_action == resident
        _finish_current_clip(controller, clock)
        assert controller.current_action == transformation.exit_action
        _finish_current_clip(controller, clock)
        assert controller.multiform.current_form == controller.catalog.default_form
    finally:
        controller.shutdown()


@pytest.mark.parametrize(("form", "entry", "dwell_ms", "interaction", "target", "transition", "target_dwell_ms"), (
    ("whiteForm", "enterWhite", 22_000, "whiteWatch", "default", "exitWhite", 45_000),
    ("lanternFarewell", "revealVeil", 30_000, "farewellLook", "default", "exitFarewell", 45_000),
    ("tiannan", "enterTiannan", 22_000, "serveTea", "default", "exitTiannan", 45_000),
    ("amethystDance", "enterGlamour", 45_000, "charmWink", "default", "exitGlamour", 45_000),
    ("whiteForm", "enterWhite", 22_000, "whiteWatch", "lanternFarewell", "formShiftOverlay", 30_000),
))
def test_ziling_peer_rotation_waits_for_the_current_clip_to_finish(
    qapp, form, entry, dwell_ms, interaction, target, transition, target_dwell_ms,
):
    class FixedRotation(Random):
        @staticmethod
        def randint(lower, upper):
            return lower

        @staticmethod
        def choice(peers):
            assert len(peers) == 4
            assert set(peers) == {
                "default", "whiteForm", "lanternFarewell", "tiannan", "amethystDance",
            } - {form}
            return target

    controller, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="ziling", wander_enabled=True, sound_enabled=False,
            autonomous_actions_enabled=False, form_switch_mode="transition",
        ),
        rng=FixedRotation(0),
    )
    clock = [500]
    controller._now_ms = lambda: clock[0]
    try:
        assert not controller.form_autoplay.candidates
        controller.dispatch_menu(MenuCommand("form", form))
        assert controller.current_action == entry
        assert controller.multiform.current_form == "default"
        _finish_current_clip(controller, clock)
        assert controller.multiform.current_form == form
        idle = controller.catalog.idle_action_for(form)
        assert controller.current_action == idle
        deadline = clock[0] + dwell_ms
        assert controller.multiform.idle_exit_deadline_ms == deadline
        assert controller.autonomous_timer.interval() == dwell_ms

        clock[0] = deadline - 1
        controller._autonomous_timeout()
        assert controller.current_action == idle
        controller.dispatch_menu(MenuCommand("action", interaction))
        assert controller.current_action == interaction
        assert not controller.wander_timer.isActive()

        clock[0] = deadline
        controller._autonomous_timeout()
        assert controller.current_action == interaction
        duration = _configured_action_duration_ms(controller.catalog.spec(interaction))
        clock[0] = controller.timeline.started_ms + duration - 1
        controller._advance_manual(clock[0])
        assert controller.current_action == interaction
        assert controller.multiform.current_form == form
        _finish_current_clip(controller, clock)

        controller._autonomous_timeout()
        assert controller.current_action == transition
        assert controller.multiform.current_form == form
        _finish_current_clip(controller, clock)
        assert controller.current_action == controller.catalog.idle_action_for(target)
        assert controller.multiform.current_form == target
        assert controller.multiform.idle_exit_deadline_ms == clock[0] + target_dwell_ms
        assert controller.wander_timer.isActive()
    finally:
        controller.shutdown()


def test_locked_ziling_form_honors_a_transformation_queued_during_entry(qapp):
    controller, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="ziling", gaze_enabled=False, auto_form_switch_enabled=False,
            form_switch_mode="transition", sound_enabled=False,
        ),
    )
    clock = [0]
    controller._now_ms = lambda: clock[0]
    try:
        controller.dispatch_menu(MenuCommand("transformation", "toWhite"))
        assert controller.current_action == "enterWhite"
        controller.dispatch_menu(MenuCommand("transformation", "toFarewell"))
        assert controller.current_action == "enterWhite"
        _finish_current_clip(controller, clock)
        assert controller.current_action == "formShiftOverlay"
        assert controller.multiform.current_form == "whiteForm"
        _finish_current_clip(controller, clock)
        assert controller.multiform.current_form == "lanternFarewell"
        assert controller.current_action == "farewellIdle"
        assert not controller.multiform.busy
        assert controller.multiform.idle_exit_deadline_ms is None
    finally:
        controller.shutdown()


def test_songyu_stationary_guzheng_holds_and_restores_with_explicit_exit(qapp):
    pet_id = "songyu"
    key = "enterGuzheng"
    entry_command = MenuCommand("transformation", key)
    controller, *_ = _controller(
        qapp,
        settings=replace(
            AppSettings(),
            pet_id=pet_id,
            wander_enabled=True,
            auto_form_switch_enabled=False,
            sound_enabled=False,
        ),
    )
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        transformation = next(
            item for item in controller.catalog.transformations if item.key == key
        )
        default = controller.catalog.default_form
        controller.dispatch_menu(entry_command)
        assert controller.current_action == transformation.enter_action
        assert controller.multiform.current_form == default

        now[0] += _configured_action_duration_ms(controller.catalog.spec(controller.current_action))
        controller._advance_manual(now[0])
        held = controller.multiform.current_form
        assert held == transformation.to_form
        assert not controller.multiform.busy
        assert controller.current_action == controller.catalog.idle_action_for(held)
        assert not controller.catalog.allows_wander_for(held)
        assert "观察方向" not in controller.menu_controller.flattened_labels()

        now[0] += transformation.max_duration_ms + 1
        controller._animation_tick()
        controller.begin_wander()
        assert not controller.wander_timer.isActive()
        assert controller.wander_target is None
        assert controller.multiform.current_form == held

        controller.dispatch_menu(MenuCommand("restore_form"))
        assert controller.multiform.current_form == held
        assert controller.current_action == transformation.exit_action
        now[0] += _configured_action_duration_ms(controller.catalog.spec(controller.current_action))
        controller._advance_manual(now[0])
        assert controller.multiform.current_form == default
        assert controller.current_action == controller.catalog.idle_action
        assert controller.wander_timer.isActive()
    finally:
        controller.shutdown()


def test_automatic_interactions_respect_form_switch_toggle(qapp):
    class PickLast:
        @staticmethod
        def randint(lower, upper):
            return upper

    controller, *_ = _controller(
        qapp,
        settings=replace(
            AppSettings(),
            gaze_enabled=False,
            auto_form_switch_enabled=False,
        ),
        catalog_factory=_progressive_catalog,
        rng=PickLast(),
    )
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller._autonomous_not_before_ms = 0
        controller._autonomous_timeout()
        assert controller.current_action == "hello"
        assert not controller.multiform.busy

        now[0] = 300
        controller._advance_manual(now[0])
        controller.dispatch_menu(MenuCommand("toggle", True, "auto_form_switch_enabled"))
        now[0] = controller._autonomous_not_before_ms
        controller._autonomous_timeout()
        assert controller.current_action == "rooftopEnter"
        assert controller.multiform.busy
    finally:
        controller.shutdown()

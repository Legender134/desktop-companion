from dataclasses import replace
from unittest.mock import Mock

import pytest

from app_support import _StaticPetRegistry, _controller
from multiform_app_support import _multiform_definition
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionRole, PetSequenceDefinition, PetSequenceStep
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings


_AREA = Rect(-1100, -80, 2800, 1000)


class AnimationClock:
    def __init__(self, app):
        self.app = app
        self.now = 0
        app._now_ms = lambda: self.now

    def tick(self, at):
        self.now = at
        self.app._animation_tick()

    def finish_action(self):
        duration = self.app.catalog.spec(self.app.timeline.action)
        milliseconds = duration.cycle_ms * (duration.loops or 1) + duration.hold_ms
        self.tick(self.app.timeline.started_ms + round(
            milliseconds * self.app._playback.speed_multiplier(self.app)
        ))


@pytest.fixture
def run_pet(qapp):
    pets = []

    def create(definition, *, at_edge=False, **preferences):
        settings = replace(
            AppSettings(pet_id=definition.pet_id, wander_enabled=False, gaze_enabled=False),
            **preferences,
        )
        app, *_ = _controller(qapp, settings=settings, pet_registry=_StaticPetRegistry(definition))
        pets.append(app)
        app._current_screen_area = lambda: _AREA
        x = _AREA.x + _AREA.width - app._pet_size().width - 1 if at_edge else 0
        app._move_window(Point(x, 250))
        return app, AnimationClock(app)

    yield create
    for app in pets:
        app.shutdown()


@pytest.fixture(scope="module")
def songyu():
    definition = PetRegistry(resource_root() / "pets", None).refresh().by_id("songyu")
    assert definition is not None
    return definition


@pytest.mark.parametrize("at_edge", (False, True))
@pytest.mark.parametrize(("sequence", "right_clips", "left_clips"), (
    (
        "flightSortie",
        ("takeoffRight", "flightCruiseRight", "flightCruiseRight", "landRight"),
        ("takeoffLeft", "moveLeft", "moveLeft", "landLeft"),
    ),
    (
        "bellFlightSortie",
        ("summonBell", "bellTakeoffRight", "bellFlightCruiseRight", "bellFlightCruiseRight",
         "bellLandRight", "dismissBell"),
        ("summonBell", "bellTakeoffLeft", "bellMoveLeft", "bellMoveLeft", "bellLandLeft",
         "dismissBell"),
    ),
))
def test_bundled_sortie_moves_in_open_direction(
    run_pet, songyu, sequence, right_clips, left_clips, at_edge,
):
    app, clock = run_pet(songyu, at_edge=at_edge, scale_percent=75)
    performed_clips = left_clips if at_edge else right_clips
    direction = -1 if at_edge else 1
    starts = Mock(wraps=app.timeline._on_start)
    app.timeline._on_start = starts
    app.dispatch_menu(MenuCommand("sequence", sequence))

    for authored, performed in zip(right_clips, performed_clips):
        assert app.timeline.action == app.current_action == authored
        assert app.behavior.current_action == performed
        starts.assert_called_with(performed)
        start = app.timeline.started_ms
        clock.tick(start)
        assert app.window.current_frame.identity == app.catalog.rendered_frames(
            performed, app._effects_quality()
        )[0].identity
        if app.catalog.definition(performed).role is ActionRole.MOVE:
            position = app._pet_position()
            clock.tick(start + 200)
            assert app._pet_position().x - position.x == pytest.approx(direction * 18, abs=1)
            clock.tick(start + 600)
            assert app._pet_position().x - position.x == pytest.approx(direction * 54, abs=1)
        clock.finish_action()

    assert app.current_action == app.catalog.idle_action
    assert not app.multiform.busy


@pytest.mark.parametrize("at_edge", (False, True))
def test_bundled_sequence_burst_eases_then_snaps_to_target(run_pet, songyu, at_edge):
    app, clock = run_pet(songyu, at_edge=at_edge)
    app.dispatch_menu(MenuCommand("sequence", "dunguangDash"))
    action = "burstLeft" if at_edge else "burstRight"
    direction = -1 if at_edge else 1
    assert app.behavior.current_action == action
    assert app.timeline.action == app.current_action == "burstRight"

    start, target = app._manual_burst_start, app._manual_burst_target
    assert start is not None and target is not None
    assert (target.x - start.x) * direction > 100
    definition = app.catalog.definition(action)
    spec = app.catalog.spec(action)
    first = spec.frame_start_ms(definition.travel_start_frame)
    last = spec.frame_start_ms(definition.travel_end_frame)
    clock.tick((first + last) // 2)
    travelled = (app._pet_position().x - start.x) * direction
    assert 0 < travelled < (target.x - start.x) * direction

    move = Mock(wraps=app._move_window)
    app._move_window = move
    clock.finish_action()
    move.assert_called_with(target)
    assert app._manual_burst_start is None and app._manual_burst_target is None
    assert app.current_action == app.catalog.idle_action


@pytest.mark.parametrize("interrupt", ("hard_cancel", "drag"))
def test_cancel_keeps_burst_at_its_displayed_position_and_discards_its_motion(run_pet, songyu, interrupt):
    app, clock = run_pet(songyu, at_edge=True)
    app.trigger_sequence("dunguangDash")
    clock.tick(120)
    target = app._manual_burst_target
    position = app._pet_position()
    assert target is not None and position.x > target.x
    move = Mock(wraps=app._move_window)
    app._move_window = move
    if interrupt == "drag":
        app._begin_drag()
        assert app.behavior.mode is BehaviorMode.DRAGGING
    else:
        assert app._hard_cancel_runtime()
    move.assert_not_called()
    assert app._manual_burst_target is None and app._manual_burst_start is None
    clock.tick(1000)
    move.assert_not_called()
    assert app._pet_position() == position


def _sequence(key, *steps):
    return PetSequenceDefinition(key, key, True, steps)


@pytest.mark.parametrize("tick_interval_ms", (5, 147))
def test_custom_sequence_move_integrates_wall_time_scale_and_speed_through_repeats(
    run_pet, tmp_path, tick_interval_ms,
):
    definition = _multiform_definition(tmp_path)
    prototype = next(action for action in definition.actions if action.action_id == "humanRight")
    move = replace(
        prototype,
        key="glideEast",
        action_id="glideEast",
        spec=replace(prototype.spec, frame_count=4, loops=1, hold_ms=40),
    )
    sequence = _sequence("twoGlides", PetSequenceStep(move.action_id, 2, 250, None, True))
    app, clock = run_pet(
        replace(definition, actions=(*definition.actions, move), sequences=(sequence,)),
        scale_percent=75, movement_speed="slow", animation_speed="slow",
    )
    app.trigger_sequence(sequence.key)
    start = app._pet_position().x
    # 400 ms of moving frames at 1.25x duration, followed by a stationary 50 ms hold.
    for repeat in range(2):
        base = repeat * 550
        for at in range(base + tick_interval_ms, base + 500, tick_interval_ms):
            clock.tick(at)
        clock.tick(base + 500)
        assert app._pet_position().x - start == pytest.approx((repeat + 1) * 28.125, abs=1)
        stopped = app._pet_position()
        clock.tick(base + 550)
        assert app._pet_position() == stopped

    assert app.multiform.busy
    clock.tick(1250)
    assert app._pet_position() == stopped
    clock.tick(1500)
    assert not app.multiform.busy


@pytest.mark.parametrize(("direction", "complete_pair"), ((1, False), (1, True), (-1, True)))
def test_custom_sortie_uses_form_movement_pairs_and_requires_both_transitions(
    run_pet, tmp_path, direction, complete_pair,
):
    definition = _multiform_definition(tmp_path)
    replacements = {
        "humanRight": dict(takeoff_action="spell", land_action="finalPose"),
        "humanLeft": dict(takeoff_action="changeEnter" if complete_pair else None,
                          land_action="changeExit"),
    }
    actions = tuple(replace(action, **replacements.get(action.action_id, {}))
                    for action in definition.actions)
    right_actions = ("spell", "humanRight", "finalPose")
    left_actions = ("changeEnter", "humanLeft", "changeExit")
    authored = right_actions if direction > 0 else left_actions
    sequence = _sequence("sortie", *(
        PetSequenceStep(action, 1, 0, None, True)
        for action in authored
    ))
    app, clock = run_pet(
        replace(definition, actions=actions, sequences=(sequence,)), at_edge=direction > 0
    )
    if direction < 0:
        app._move_window(Point(_AREA.x + 1, 250))
    app.trigger_sequence(sequence.key)

    performed = authored
    if complete_pair:
        performed = left_actions if direction > 0 else right_actions
    for action in performed:
        assert app.behavior.current_action == action
        if app.catalog.definition(action).role is ActionRole.MOVE:
            start = app._pet_position().x
            clock.tick(app.timeline.started_ms + 90)
            x = app._pet_position().x
            if complete_pair:
                assert x == pytest.approx(start - direction * 10.8, abs=1)
            else:
                assert x == _AREA.x + _AREA.width - app._pet_size().width
        clock.finish_action()
    assert not app.multiform.busy


def test_drag_during_cruise_discards_pending_mirrored_steps(run_pet, songyu):
    app, clock = run_pet(songyu, at_edge=True)
    app.trigger_sequence("flightSortie")
    assert app.behavior.current_action == "takeoffLeft"
    clock.finish_action()
    clock.tick(clock.now + 350)
    assert app.behavior.current_action == "moveLeft"

    app._begin_drag()
    position = app._pet_position()
    clock.tick(clock.now + 1500)
    assert app._pet_position() == position
    assert not app.multiform.busy
    app.behavior.end_drag()
    app._move_window(Point(0, 250))
    app.trigger_sequence("flightSortie")
    assert app.behavior.current_action == "takeoffRight"
    clock.finish_action()
    assert app.behavior.current_action == "flightCruiseRight"


@pytest.mark.parametrize("complete_pair", (False, True))
def test_explicit_cruise_mirror_inherits_form_transition_bindings(run_pet, tmp_path, complete_pair):
    definition = _multiform_definition(tmp_path)
    prototypes = {action.action_id: action for action in definition.actions}
    right = replace(prototypes["humanRight"], takeoff_action="spell", land_action="finalPose")
    left = replace(
        prototypes["humanLeft"], layers=right.layers, mirror_of=right.action_id,
        takeoff_action="changeEnter" if complete_pair else None, land_action="changeExit",
    )
    cruise_right = replace(
        right, key="cruiseEast", action_id="cruiseEast", spec=replace(right.spec, loops=1),
        takeoff_action=None, land_action=None,
    )
    cruise_left = replace(
        left, key="cruiseWest", action_id="cruiseWest", spec=replace(left.spec, loops=1),
        mirror_of=cruise_right.action_id, takeoff_action=None, land_action=None,
    )
    prototypes[right.action_id] = right
    prototypes[left.action_id] = left
    authored = ("spell", cruise_right.action_id, "finalPose")
    sequence = _sequence("cruise", *(PetSequenceStep(action, 1, 0, None, True) for action in authored))
    app, clock = run_pet(replace(
        definition, actions=(*prototypes.values(), cruise_right, cruise_left), sequences=(sequence,),
    ), at_edge=True)

    app.trigger_sequence(sequence.key)
    expected = ("changeEnter", cruise_left.action_id, "changeExit") if complete_pair else authored
    for source, performed in zip(authored, expected):
        assert app.timeline.action == source
        assert app.behavior.current_action == performed
        clock.tick(app.timeline.started_ms)
        assert app.window.current_frame.identity[1] == performed
        if source == cruise_right.action_id:
            start = app._pet_position().x
            clock.tick(app.timeline.started_ms + 90)
            if complete_pair:
                assert app._pet_position().x == pytest.approx(start - 10.8, abs=1)
            else:
                assert app._pet_position().x == _AREA.x + _AREA.width - app._pet_size().width
        clock.finish_action()
    assert not app.multiform.busy


def test_form_move_prefers_its_declared_opposite_over_another_mirror(run_pet, tmp_path):
    definition = _multiform_definition(tmp_path)
    left = next(action for action in definition.actions if action.action_id == "humanLeft")
    preferred = replace(left, mirror_of="humanRight")
    alternative = replace(preferred, key="alternativeLeft", action_id="alternativeLeft")
    actions = (alternative, *(preferred if action is left else action for action in definition.actions))
    sequence = _sequence("glide", PetSequenceStep("humanRight", 1, 0, None, True))
    app, clock = run_pet(replace(definition, actions=actions, sequences=(sequence,)), at_edge=True)
    app.trigger_sequence(sequence.key)
    assert app.behavior.current_action == "humanLeft"
    clock.finish_action()
    assert not app.multiform.busy


def test_early_sequence_exit_discards_unused_mirrored_actions(run_pet, tmp_path):
    definition = _multiform_definition(tmp_path)
    sequence = _sequence(
        "journey", PetSequenceStep("humanRight", 1, 0, "whiteFox", True),
        PetSequenceStep("foxRight", 1, 0, None, True),
    )
    app, clock = run_pet(
        replace(definition, sequences=(sequence,)), at_edge=True, form_switch_mode="transition",
    )
    app.trigger_sequence(sequence.key)
    assert app.behavior.current_action == "humanLeft"

    app.dispatch_menu(MenuCommand("form", "fullHuman"))
    clock.finish_action()
    assert app.multiform.current_form == "whiteFox"
    assert app.timeline.action == app.behavior.current_action == "changeExit"


def test_custom_burst_repeats_prepare_a_new_target_and_hold_still(run_pet, tmp_path):
    definition = _multiform_definition(tmp_path)
    prototype = next(action for action in definition.actions if action.action_id == "humanRight")
    single_burst = replace(
        prototype,
        key="lunge",
        action_id="lunge",
        role=ActionRole.BURST_MOVE,
        spec=replace(prototype.spec, frame_count=4, loops=1),
    )
    sequence = _sequence("twoLunges", PetSequenceStep(single_burst.action_id, 2, 200, None, True))
    app, clock = run_pet(replace(
        definition, actions=(*definition.actions, single_burst), sequences=(sequence,),
    ))
    app.trigger_sequence(sequence.key)
    first_target = app._manual_burst_target
    assert first_target is not None
    clock.finish_action()
    assert app._manual_burst_start == first_target
    second_target = app._manual_burst_target
    assert second_target.x > first_target.x
    clock.finish_action()
    assert app._pet_position() == second_target
    assert app._manual_burst_start is None and app._manual_burst_target is None
    clock.tick(950)
    assert app._pet_position() == second_target
    clock.tick(1000)
    assert not app.multiform.busy

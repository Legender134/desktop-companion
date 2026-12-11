
from dataclasses import replace
from random import Random
from threading import get_ident
import wave

import pytest

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import (
    ActionId,
    ActionRole,
    PetFormDefinition,
    PetFormTransitionEffect,
    PetSequenceDefinition,
    PetSequenceStep,
    PetStateActionChoice,
    PetTransformationDefinition,
)
from shiyi_desktop_pet.multiform import MultiformController, RuntimeCommandKind
from shiyi_desktop_pet.settings import AppSettings

from app_support import _StaticPetRegistry, _controller
from multiform_app_support import _multiform_definition


FORM_KEYS = ("default", "white", "farewell", "tiannan", "glamour")


class RecordingRandom(Random):
    def __init__(self, index=0):
        super().__init__(0)
        self.index = index
        self.choices_seen = []
        self.ranges_seen = []

    def choice(self, candidates):
        self.choices_seen.append(tuple(candidates))
        return candidates[self.index]

    def randint(self, minimum, maximum):
        self.ranges_seen.append((minimum, maximum))
        return maximum


def form(key, minimum=1000, maximum=2000, interactions=1):
    return PetFormDefinition(
        key=key,
        label=key,
        idle_action=f"{key}Idle",
        move_right_action=f"{key}Right",
        move_left_action=f"{key}Left",
        gaze_action=None,
        representative_action=f"{key}Idle",
        interaction_actions=tuple(f"{key}Interact{i}" for i in range(interactions)),
        min_duration_ms=minimum,
        max_duration_ms=maximum,
    )


def transformation(source, target, enter, exit, minimum=100, maximum=900):
    return PetTransformationDefinition(
        key=f"{source}To{target}",
        label=f"{source} to {target}",
        from_form=source,
        to_form=target,
        enter_action=enter,
        resident_actions=(PetStateActionChoice("reside", 1),),
        exit_action=exit,
        min_duration_ms=minimum,
        max_duration_ms=maximum,
        show_in_menu=True,
    )


def controller(*, rng=None, forms=None, transformations=(), sequences=(), overlay=True, hold=False):
    return MultiformController(
        default_form="default",
        forms=forms if forms is not None else tuple(form(key) for key in FORM_KEYS),
        transformations=transformations,
        sequences=sequences,
        rng=rng if rng is not None else RecordingRandom(),
        form_transition_effect=PetFormTransitionEffect("formShiftOverlay", 1) if overlay else None,
        form_rotation_mode="peerUniform",
        now_ms=100,
        hold_form=hold,
    )


def select(state, target, now_ms, *, mode="instant", hold=False, action=None):
    return state.request_form(
        target, now_ms=now_ms, hold_form=hold, switch_mode=mode, action=action
    )


@pytest.mark.parametrize("current", FORM_KEYS)
@pytest.mark.parametrize("chosen_index", range(len(FORM_KEYS) - 1))
def test_each_other_form_is_a_candidate_exactly_once(current, chosen_index):
    rng = RecordingRandom(chosen_index)
    state = controller(rng=rng)
    if current != "default":
        select(state, current, 100)
    assert state.idle_exit_deadline_ms == 2100
    assert state.request_due_peer_switch(2099) is None
    assert rng.choices_seen == []

    others = tuple(form_key for form_key in FORM_KEYS if form_key != current)
    command = state.request_due_peer_switch(2100)
    assert rng.choices_seen == [others]
    assert command.action == "formShiftOverlay"
    assert state.current_form == current
    assert state.transition_overlay == (current, others[chosen_index])
    assert state.idle_exit_deadline_ms is None

    landing = state.action_finished(2300)
    assert landing.kind is RuntimeCommandKind.SET_FORM
    assert landing.form == state.current_form == others[chosen_index]
    assert state.transition_overlay is None
    assert state.idle_exit_deadline_ms == 4300


def test_explicit_transformation_keeps_its_own_clip_for_a_shared_route():
    first = transformation("default", "white", "firstEntrance", "firstExit")
    second = replace(first, key="alternateEntrance", enter_action="secondEntrance")
    state = controller(transformations=(first, second))
    command = state.request_transformation(first.key, manual=True, now_ms=100, switch_mode="transition")
    assert (command.action, command.started_key) == ("firstEntrance", first.key)
    assert state.action_finished(200).form == "white"


def test_duration_precedence_and_fallback_scale_with_interaction_count():
    rng = RecordingRandom()
    forms = (
        form("default", None, None, interactions=1),
        form("white", None, None, interactions=4),
        form("farewell", 600, 750, interactions=4),
        form("glamour", None, None, interactions=2),
        form("tiannan", None, None, interactions=80),
    )
    state = controller(
        rng=rng,
        forms=forms,
        transformations=(
            transformation("default", "farewell", "farewellOn", "farewellOff"),
            transformation("default", "glamour", "glamourOn", "glamourOff", 500, 550),
        ),
    )
    for key, expected_maximum in (
        ("white", 120_000), ("farewell", 750), ("glamour", 550), ("tiannan", 1_200_000)
    ):
        select(state, key, 150)
        assert state.idle_exit_deadline_ms == 150 + expected_maximum
    assert rng.ranges_seen == [
        (15_000, 30_000), (60_000, 120_000), (600, 750), (500, 550),
        (1_200_000, 1_200_000),
    ]


@pytest.mark.parametrize("locked_form", ("default", "white"))
def test_lock_pauses_dwell_through_same_form_action_and_cancellation(locked_form):
    state = controller()
    if locked_form != "default":
        select(state, locked_form, 100)
    state.set_hold_form(True, 600)
    assert state.idle_exit_deadline_ms is None
    assert state.request_due_peer_switch(10_000) is None

    same_form = select(state, locked_form, 11_000, hold=True, action="favorite")
    assert same_form.action == "favorite"
    assert state.action_finished(12_000).kind is RuntimeCommandKind.FINISH
    assert state.hard_cancel(13_000)[0].form == locked_form
    state.set_hold_form(False, 15_000)
    assert state.current_form == locked_form
    assert state.idle_exit_deadline_ms == 16_500
    assert state.request_due_peer_switch(16_499) is None
    assert state.request_due_peer_switch(16_500).action == "formShiftOverlay"
    assert state.action_finished(16_700).form != locked_form


def test_peer_mode_with_only_default_has_no_timer():
    rng = RecordingRandom()
    state = controller(rng=rng, forms=(form("default"),))
    assert state.idle_exit_deadline_ms is None
    assert state.request_due_peer_switch(4000) is None
    assert rng.choices_seen == []


@pytest.mark.parametrize(
    "forward,backward,expected",
    [(True, True, "whiteToFarewellEnter"), (False, True, "farewellToWhiteExit"), (False, False, "formShiftOverlay")],
)
def test_peer_switch_prefers_forward_then_reverse_then_shared_effect(forward, backward, expected):
    transformations = []
    if forward:
        transformations.append(
            transformation("white", "farewell", "whiteToFarewellEnter", "whiteToFarewellExit")
        )
    if backward:
        transformations.append(
            transformation("farewell", "white", "farewellToWhiteEnter", "farewellToWhiteExit")
        )
    state = controller(transformations=tuple(transformations))
    select(state, "white", 200)
    opening = select(state, "farewell", 500, mode="transition", action="greeting")
    assert opening.kind is RuntimeCommandKind.PLAY
    assert opening.action == expected
    assert state.current_form == "white"
    assert state.transition_overlay == (("white", "farewell") if not forward and not backward else None)

    landing = state.action_finished(700)
    assert landing.form == state.current_form == "farewell"
    assert landing.action == "greeting"
    assert state.action_finished(1000).kind is RuntimeCommandKind.FINISH
    assert state.idle_exit_deadline_ms == 2700


def test_missing_shared_effect_falls_back_through_authored_default_edges():
    state = controller(
        overlay=False,
        transformations=tuple(
            transformation("default", key, f"{key}On", f"{key}Off")
            for key in FORM_KEYS if key != "default"
        ),
    )
    select(state, "white", 200)
    assert select(state, "tiannan", 500, mode="transition").action == "whiteOff"
    assert state.current_form == "white"
    halfway = state.action_finished(700)
    assert halfway.form == state.current_form == "default"
    assert halfway.action == "tiannanOn"
    assert state.action_finished(900).form == state.current_form == "tiannan"


def test_latest_queued_switch_runs_from_actual_landing_form():
    state = controller()
    select(state, "white", 200)
    assert select(state, "farewell", 500, mode="transition").action == "formShiftOverlay"
    assert select(state, "tiannan", 550, mode="transition") is None
    assert select(state, "glamour", 600, mode="transition") is None

    chained = state.action_finished(700)
    assert chained.form == state.current_form == "farewell"
    assert chained.action == "formShiftOverlay"
    assert state.transition_overlay == ("farewell", "glamour")
    assert state.action_finished(900).form == state.current_form == "glamour"


@pytest.mark.parametrize("interruption", ("queued", "stop", "restore"))
@pytest.mark.parametrize("reselect", ("form", "transformation"))
def test_reselecting_switch_destination_keeps_clip_and_clears_interruption(interruption, reselect):
    change = transformation("white", "farewell", "farewellOn", "farewellOff")
    state = controller(transformations=(change,))
    select(state, "white", 200)
    assert select(state, "farewell", 500, mode="transition", action="greeting").action == "farewellOn"

    if interruption == "queued":
        assert select(state, "glamour", 550, mode="transition") is None
    elif interruption == "stop":
        assert state.request_stop() is None
    else:
        assert state.request_restore(550) is None

    if reselect == "form":
        assert select(state, "farewell", 600, mode="transition", action="updatedGreeting") is None
        expected_action = "updatedGreeting"
    else:
        assert state.request_transformation(
            change.key, manual=True, now_ms=600, switch_mode="transition"
        ) is None
        expected_action = "greeting"

    assert state.current_form == "white"
    landing = state.action_finished(700)
    assert landing.form == state.current_form == "farewell"
    assert landing.action == expected_action
    assert state.action_finished(850).kind is RuntimeCommandKind.FINISH


@pytest.mark.parametrize("restore", (False, True))
def test_safe_sequence_boundary_switches_from_scripted_form(restore):
    sequence = PetSequenceDefinition(
        "ritual", "Ritual", True,
        (
            PetSequenceStep("summon", 1, 0, "white", True),
            PetSequenceStep("finish", 1, 0, "default", False),
        ),
    )
    state = controller(sequences=(sequence,))
    assert state.request_sequence("ritual", manual=True, now_ms=200).action == "summon"
    if restore:
        assert state.request_restore(220) is None
        target = "default"
    else:
        assert select(state, "farewell", 220, mode="transition") is None
        target = "farewell"

    boundary = state.action_finished(300)
    assert boundary.form == state.current_form == "white"
    assert boundary.action == "formShiftOverlay"
    assert state.transition_overlay == ("white", target)
    assert state.action_finished(500).form == state.current_form == target


def peer_app(qapp, tmp_path, *, enter_loops=1, overlay_loops=None, **settings):
    definition = _multiform_definition(tmp_path)
    audio_path = tmp_path / "overlay.wav"
    with wave.open(str(audio_path), "wb") as audio:
        audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
        audio.writeframes(bytes(3200))
    actions = tuple(
        replace(
            action,
            spec=replace(action.spec, loops=overlay_loops, hold_ms=50),
            role=ActionRole.MOVE,
            direction=1,
            audio_path=audio_path,
        )
        if action.key == "qualitySpell"
        else replace(action, spec=replace(action.spec, loops=enter_loops))
        if action.key == "changeEnter"
        else replace(action, autoplay_weight=10)
        if action.key in {"humanRight", "humanLeft", "foxRight", "foxLeft"}
        else action
        for action in definition.actions
    )
    forms = tuple(
        replace(item, min_duration_ms=2000, max_duration_ms=2000)
        for item in definition.forms
    )
    definition = replace(
        definition,
        forms=forms,
        actions=actions,
        form_rotation_mode="peerUniform",
        form_transition_effect=PetFormTransitionEffect("qualitySpell", 1),
    )
    app, *_ = _controller(
        qapp,
        settings=replace(
            AppSettings(pet_id=definition.pet_id, gaze_enabled=False, wander_enabled=False),
            **settings,
        ),
        pet_registry=_StaticPetRegistry(definition),
    )
    return app, audio_path


@pytest.mark.parametrize("overlay_loops", (None, 4))
def test_scripted_overlay_uses_both_render_paths_and_synced_audio(
    qapp, qtbot, tmp_path, monkeypatch, overlay_loops
):
    app, audio_path = peer_app(
        qapp, tmp_path, form_switch_mode="transition", overlay_loops=overlay_loops
    )
    clock = [100]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    played_audio = []
    monkeypatch.setattr(
        app._audio_player, "play", lambda path, **_: played_audio.append((path, clock[0]))
    )
    transition_frame = app.catalog.transition_frame
    first_composition = True
    gui_thread = get_ident()

    def compose_with_cold_atlas(*args):
        nonlocal first_composition
        if first_composition:
            first_composition = False
            assert get_ident() != gui_thread
            clock[0] += 600
        return transition_frame(*args)

    monkeypatch.setattr(app.catalog, "transition_frame", compose_with_cold_atlas)
    render = app.catalog.rendered_frame
    cold_target = True

    def render_with_cold_target(action, index, quality="full"):
        nonlocal cold_target
        if cold_target and action == app.catalog.idle_action_for("fullHuman"):
            cold_target = False
            assert get_ident() != gui_thread
            assert app.window.current_frame is original_frame
            assert not played_audio
            clock[0] += 400
        return render(action, index, quality)

    monkeypatch.setattr(app.catalog, "rendered_frame", render_with_cold_target)
    app._started = True
    try:
        select(app.multiform, "whiteFox", clock[0])
        app._resume_base_mode()
        original_frame = app.window.current_frame
        app.catalog.clear_frame_cache()
        original_position = app._pet_position()
        app.dispatch_menu(MenuCommand("form", "fullHuman"))
        assert app._current_form() == "whiteFox"
        assert app.timeline.action == "qualitySpell"
        started = app.timeline.started_ms
        assert not cold_target and started == 1100
        assert played_audio == [(audio_path, started)]
        overlay = ("whiteFox", "fullHuman")
        source = app.catalog.frame_request_key("qualitySpell", 0, "full", overlay=overlay)
        assert app.window.current_frame.identity == source

        clock[0] = started + 100
        app._render_current_frame()
        target = app.catalog.frame_request_key("qualitySpell", 1, "full", overlay=overlay)
        qtbot.waitUntil(lambda: app.window.current_frame.identity == target)
        assert app._current_form() == "whiteFox"

        clock[0] = started + 249
        app._advance_manual(clock[0])
        assert app.window.current_frame.identity == target
        assert app._current_form() == "whiteFox"
        assert app._pet_position() == original_position
        assert played_audio == [(audio_path, started)]

        clock[0] = started + 250
        app._advance_manual(clock[0])
        assert app._current_form() == "fullHuman"
        assert app.timeline.action == app.catalog.idle_action_for("fullHuman")
        assert app.multiform.idle_exit_deadline_ms == clock[0] + 2000
        assert app.behavior.mode is BehaviorMode.IDLE
    finally:
        app.shutdown()


@pytest.mark.parametrize("enter_loops", (2, None))
def test_bespoke_switch_honors_finite_repeats_and_bounds_infinite_loops(
    qapp, tmp_path, monkeypatch, enter_loops
):
    app, _ = peer_app(qapp, tmp_path, form_switch_mode="transition", enter_loops=enter_loops)
    clock = [100]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        assert app.timeline.action == "changeEnter"
        assert app._current_form() == "human"
        if enter_loops == 2:
            clock[0] = 300
            app._advance_manual(clock[0])
            assert app._current_form() == "human"
            assert app.timeline.action == "changeEnter"

        clock[0] = 100 + 200 * (enter_loops or 1)
        app._advance_manual(clock[0])
        assert app._current_form() == "whiteFox"
        assert app.timeline.action == "foxIdle"
    finally:
        app.shutdown()


@pytest.mark.parametrize("manual_switch_mode", ("instant", "transition"))
def test_peer_timer_waits_for_ordinary_action_and_stays_armed_after_landing(
    qapp, tmp_path, monkeypatch, manual_switch_mode
):
    app, _ = peer_app(qapp, tmp_path, form_switch_mode=manual_switch_mode)
    clock = [app.multiform.idle_exit_deadline_ms - 20]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        assert app._form_switch_eligible()
        app.trigger_action("spell")
        assert not app._form_switch_eligible()
        clock[0] += 30
        assert not app._try_due_form_switch(clock[0])
        clock[0] += 70
        app._advance_manual(clock[0])
        assert app._form_switch_eligible()
        assert app._try_due_form_switch(clock[0])

        assert app.timeline.action == "changeEnter"
        assert app._current_form() == "human"
        clock[0] += 200
        app._advance_manual(clock[0])
        assert app._current_form() in {"whiteFox", "fullHuman"}
        assert app.multiform.idle_exit_deadline_ms == clock[0] + 2000
        assert app.behavior.mode is BehaviorMode.IDLE
    finally:
        app.shutdown()


def test_locked_peer_keeps_wandering_and_uses_its_ordinary_actions(qapp, tmp_path, monkeypatch):
    app, _ = peer_app(qapp, tmp_path, auto_form_switch_enabled=False, wander_enabled=True,
                      form_switch_mode="instant")
    clock = [100]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        app.trigger_action(ActionId.RANDOM, manual=False)
        assert app.current_action == "foxResident"
        clock[0] = 200
        app._advance_manual(clock[0])

        clock[0] = 20_000
        app.begin_wander()
        assert app.wander_target is not None
        assert app._wander_action in {"foxLeft", "foxRight"}
        assert not app._try_due_form_switch(clock[0])
        app._begin_drag()
        assert app._current_form() == "whiteFox"
        assert app.multiform.idle_exit_deadline_ms is None
    finally:
        app.shutdown()


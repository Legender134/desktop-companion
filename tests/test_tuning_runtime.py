from dataclasses import replace
from random import Random
from unittest.mock import Mock

import pytest

from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.autoplay import AutoplayBucketScheduler
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.models import (
    ActionId,
    PetAutoplayDefinition,
    PetSequenceDefinition,
    PetSequenceStep,
    PetTransformationDefinition,
)
from shiyi_desktop_pet.multiform import MultiformController, RuntimeCommandKind
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.settings import AppSettings, PetOverrides

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry, _controller
from multiform_app_support import _multiform_definition
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest


def _edit_runtime(app, **changes):
    pet_id = app.catalog.pet_id
    overrides = replace(app.settings.overrides_for(pet_id), **changes)
    app._settings = replace(app.settings, pet_overrides={pet_id: overrides})
    app._on_pet_runtime_overrides_changed(pet_id)


def test_live_interaction_weights_stop_automatic_actions_and_preserve_manual_play(qapp):
    app, *_ = _controller(qapp, settings=AppSettings(pet_id="shiyi", gaze_enabled=False))
    try:
        pool = app.catalog.interaction_actions_for(app._current_form())
        weights = dict.fromkeys(pool, 0)
        weights["waving"] = 100
        _edit_runtime(app, action_weights=weights)
        assert app._playback.choose_random_action(app, manual=False) == ActionId.WAVE
        assert app._choose_random_action() == ActionId.WAVE

        _edit_runtime(app, action_weights={**weights, "waving": 0})
        assert not app.autonomous_timer.isActive()
        assert app._choose_random_action() == ActionId.IDLE
        app.trigger_action(ActionId.RANDOM, manual=False)
        assert app.current_action == ActionId.IDLE
        app.trigger_action(ActionId.WAVE)
        assert app.current_action == ActionId.WAVE
    finally:
        app.shutdown()


@pytest.mark.parametrize("pet_id", ["yuanyao", "otherPet"])
def test_ghost_unveil_is_manual_only_for_yuanyao(qapp, tmp_path, pet_id):
    manifest = dynamic_manifest(pet_id)
    manifest["defaultForm"] = "ghostFog"
    manifest["forms"]["ghostFog"] = manifest["forms"].pop("default")
    manifest["forms"]["ghostFog"]["interactionActions"].append("ghostUnveil")
    manifest["actions"]["hello"]["autoplayWeight"] = 0
    manifest["actions"]["ghostUnveil"] = dict(
        manifest["actions"]["manualShowcase"], autoplayWeight=0, showInMenu=True,
    )
    write_fixture_atlases(write_manifest(tmp_path, manifest), manifest)
    app, *_ = _controller(
        qapp, settings=AppSettings(pet_id=pet_id, sound_enabled=False, gaze_enabled=False),
        pet_registry=PetRegistry(tmp_path, None),
    )
    try:
        pet = app.primary_instance
        assert "ghostUnveil" in pet.definition.forms[0].interaction_actions
        assert pet.catalog.forms_for_action("ghostUnveil") == ("ghostFog",)
        assert pet.catalog.definition("ghostUnveil").show_in_menu
        assert "ghostUnveil" in dict(pet.catalog.action_menu_items("ghostFog")).values()
        chat = pet.definition.chat_actions_by_form()["ghostFog"]
        assert "manualShowcase" in chat  # Ordinary zero-weight interactions remain eligible.
        assert ("ghostUnveil" in chat) == (pet_id != "yuanyao")
        assert pet.chat_action_ids() == chat
        fallback = dict(pet._playback.random_candidates(pet, manual=False))
        assert fallback["hello"] == 1
        assert ("ghostUnveil" in fallback) == (pet_id != "yuanyao")

        _edit_runtime(app, action_weights={"ghostUnveil": 100, "hello": 0, "manualShowcase": 7})
        assert pet._effective_action_weight("ghostUnveil", 0) == 100
        expected = {"manualShowcase": 7}
        if pet_id != "yuanyao":
            expected["ghostUnveil"] = 100
        assert dict(pet._playback._interaction_weights(pet, manual=False)) == expected
        assert dict(pet._playback.random_candidates(pet, manual=False)) == expected
        if pet_id == "yuanyao":
            pet.play_chat_action("ghostUnveil")
            assert pet.current_action == "rest"
            pet.trigger_action("ghostUnveil", manual=False)
            assert pet.current_action == "rest"
        pet.trigger_action("ghostUnveil", manual=True, target_form="ghostFog")
        assert pet.current_action == "ghostUnveil"
    finally:
        app.shutdown()


def test_wander_ordinary_and_ratio_plans_filter_zero_weight_before_sampling(qapp, monkeypatch):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="ziling", gaze_enabled=False, wander_enabled=True, sound_enabled=False
    ))
    try:
        movement_weights = {"moveLeft": 0, "moveRight": 0, "burstLeft": 75, "burstRight": 75}
        _edit_runtime(app, action_weights=movement_weights)
        assert app._choose_wander_action(-1, 20_000) == "burstLeft"
        assert app._choose_wander_action(1, 20_000) == "burstRight"
        area = Rect(0, 0, 1920, 1080)
        monkeypatch.setattr(app, "_current_screen_area", lambda: area)
        app._move_window(Point(100, 200))
        current = app._pet_position()
        result = app._choose_ratio_wander_plan(current, current, 1, area)
        assert result is not None and result[0] in ("burstLeft", "burstRight")

        _edit_runtime(app, action_weights=dict.fromkeys(movement_weights, 0))
        assert app._choose_ratio_wander_plan(current, current, 1, area) is None
        assert app._choose_wander_action(1, 20_000) is None
        assert not app.wander_timer.isActive()
        assert app.ui.state.wander_reason == "此形态暂停"
        app.begin_wander()
        assert app.wander_target is None
        app.trigger_action("moveRight")
        assert app.current_action == "moveRight"
    finally:
        app.shutdown()


def test_positive_movement_override_enables_initially_manual_form_wandering(qapp):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="songyu", sound_enabled=False, gaze_enabled=False, wander_enabled=True,
        form_switch_mode="instant",
    ))
    try:
        app._request_form("guzheng")
        assert app.ui.state.wander_reason == "此形态暂停"
        _edit_runtime(app, action_weights={"guzhengMoveLeft": 80, "guzhengMoveRight": 80})
        assert not app.ui.state.wander_reason
        assert app.wander_timer.isActive()
        assert app._choose_wander_action(-1, 200) == "guzhengMoveLeft"
    finally:
        app.shutdown()


def test_scheduler_applies_override_to_each_transformation_source_form():
    autoplay = PetAutoplayDefinition("movement", 25, 100, 100, ())
    default = PetTransformationDefinition(
        "fromDefault", "Transform", "default", "next", "enter", (), "exit",
        1_000, 2_000, True, autoplay,
    )
    floating = replace(default, key="fromFloat", from_form="float")
    hidden = replace(default, key="fromHidden", from_form="hidden")
    overrides = {"default": 0, "float": 80, "hidden": 0}
    rng = Random(0)
    scheduler = AutoplayBucketScheduler(
        (default, floating, hidden), (),
        rng=rng,
        effective_weight=lambda _, form: overrides[form],
    )
    scheduler.reset(0)
    assert [(candidate.form, candidate.autoplay.weight) for candidate in scheduler.candidates] == [
        ("float", 80)
    ]
    assert scheduler.next_deadline_ms("default") is None
    assert scheduler.choose_due(100, "hidden", rng) is None
    assert scheduler.choose_due(100, "float", rng).key == "fromFloat"


def test_runtime_scheduler_rebuilds_live_and_an_all_zero_bucket_stays_empty(qapp, tmp_path):
    pet = _multiform_definition(tmp_path)
    app, *_ = _controller(
        qapp, settings=AppSettings(pet_id=pet.pet_id, gaze_enabled=False),
        pet_registry=_StaticPetRegistry(pet),
    )
    try:
        candidates = app.form_autoplay.candidates
        assert candidates
        assert all(entry.kind == "transformation" for entry in candidates)
        weights = {candidate.key: 0 for candidate in candidates}
        surviving = candidates[0]
        _edit_runtime(app, action_weights={**weights, surviving.key: 94})
        assert [(entry.key, entry.autoplay.weight) for entry in app.form_autoplay.candidates] == [
            (surviving.key, 94)
        ]
        _edit_runtime(app, action_weights=weights)
        assert app.form_autoplay.candidates == ()
        assert app.form_autoplay.next_deadline_ms() is None
        assert app.trigger_transformation("whiteFoxChange", manual=True)
    finally:
        app.shutdown()


def test_due_active_form_event_starts_and_consumes_its_bucket(qapp, tmp_path, monkeypatch):
    pet = _multiform_definition(tmp_path)
    autoplay = PetAutoplayDefinition("activeForm", 28, 100, 100, ())
    by_form = {
        form.key: (PetSequenceStep(form.move_right_action, 1, 0, None, True),)
        for form in pet.forms
    }
    sequence = PetSequenceDefinition(
        "activePatrol", "Patrol", True, by_form[pet.default_form], autoplay,
        "moveRight", by_form,
    )
    change = replace(
        pet.transformations[1],
        key="foxToHuman", from_form="whiteFox", enter_action="finalPose", autoplay=autoplay,
    )
    pet = replace(pet, sequences=(*pet.sequences, sequence), transformations=(*pet.transformations, change))
    first_action = "finalPose"

    app, *_ = _controller(
        qapp,
        settings=AppSettings(pet_id=pet.pet_id, gaze_enabled=False, form_switch_mode="instant"),
        pet_registry=_StaticPetRegistry(pet),
    )
    clock = [0]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        assert all(entry.kind != "sequence" for entry in app.form_autoplay.candidates)
        assert not app.trigger_transformation("foxToHuman", manual=False)
        app._request_form("whiteFox")
        assert app._current_form() == "whiteFox"
        app.form_autoplay.deadlines["activeForm"] = 100
        clock[0] = 100
        assert app._try_due_form_switch(clock[0])
        assert app.current_action == first_action
        assert app.form_autoplay.deadlines["activeForm"] == 200
    finally:
        app.shutdown()


def test_rejected_script_offer_retries_without_consuming_its_bucket(qapp, tmp_path, monkeypatch):
    pet = _multiform_definition(tmp_path)
    app, *_ = _controller(
        qapp, settings=AppSettings(pet_id=pet.pet_id, gaze_enabled=False),
        pet_registry=_StaticPetRegistry(pet),
    )
    monkeypatch.setattr(app, "_now_ms", lambda: 100)
    monkeypatch.setattr(app, "trigger_transformation", lambda *args, **kwargs: False)
    monkeypatch.setattr(app, "trigger_sequence", lambda *args, **kwargs: False)
    try:
        app.form_autoplay.deadlines["rare"] = 100
        assert not app._try_due_form_switch(100)
        assert app.autonomous_timer.interval() == app.form_autoplay.DEFER_DELAY_MS
        assert app.form_autoplay.deadlines["rare"] == 100
        app._autonomous_timeout()
        assert app.current_action == app.catalog.idle_action
        assert app.autonomous_timer.interval() == app.form_autoplay.DEFER_DELAY_MS
    finally:
        app.shutdown()


@pytest.mark.parametrize("overrides", [
    PetOverrides(action_weights={"finalPose": 0}), PetOverrides(form_weights={"whiteFox": 0}),
])
def test_blocked_script_step_or_destination_filters_candidate_and_direct_auto_call(
    qapp, tmp_path, overrides
):
    pet = _multiform_definition(tmp_path)
    app, *_ = _controller(
        qapp,
        settings=AppSettings(pet_id=pet.pet_id, gaze_enabled=False),
        pet_registry=_StaticPetRegistry(pet),
    )
    try:
        _edit_runtime(app, form_weights=overrides.form_weights, action_weights=overrides.action_weights)
        assert "ritual" not in {candidate.key for candidate in app.form_autoplay.candidates}
        assert not app.trigger_sequence("ritual", manual=False)
        assert app.trigger_sequence("ritual", manual=True)
        assert app.current_action == "spell"
    finally:
        app.shutdown()


def test_all_zero_resident_actions_leave_animation_in_the_forms_idle_pose(tmp_path):
    pet = _multiform_definition(tmp_path)
    runtime = MultiformController(
        default_form=pet.default_form, forms=pet.forms, transformations=pet.transformations,
        sequences=pet.sequences, rng=Random(0)
    )
    runtime.set_tuning({}, {"foxResident": 0}, 0)
    command = runtime.request_transformation("whiteFoxChange", manual=True, now_ms=0)
    assert command.action == "changeEnter"
    idle = runtime.action_finished(200)
    assert idle.kind is RuntimeCommandKind.SET_FORM
    assert idle.form == "whiteFox" and idle.action is None
    assert runtime.idle_exit_deadline_ms == 300


def test_weighted_resident_exit_honors_instant_switch_at_the_clip_boundary(tmp_path):
    pet = _multiform_definition(tmp_path)
    runtime = MultiformController(
        default_form=pet.default_form, forms=pet.forms, transformations=pet.transformations,
        sequences=pet.sequences, rng=Random(0)
    )
    runtime.set_tuning({"human": 0, "whiteFox": 100, "fullHuman": 0}, {}, 0)
    deadline = runtime.idle_exit_deadline_ms
    assert deadline is not None
    assert runtime.request_due_weighted_switch(deadline).action == "changeEnter"
    assert runtime.action_finished(deadline + 200).action == "foxResident"

    runtime.set_tuning({"human": 0, "whiteFox": 0, "fullHuman": 100}, {}, deadline + 210)
    runtime.set_automatic_switch_mode("instant")
    change = runtime.action_finished(deadline + 300)
    assert change.kind is RuntimeCommandKind.SET_FORM
    assert change.action is None and change.form == "fullHuman"


@pytest.mark.parametrize("tune_before_sequence", [True, False])
def test_songyu_weighted_rotation_resumes_after_flight_sequence(
    qapp, monkeypatch, tune_before_sequence
):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="songyu", gaze_enabled=False, sound_enabled=False, form_switch_mode="instant"
    ))
    weights = {"default": 0, "bell": 100, "guzheng": 0}
    clock = [0]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        if tune_before_sequence:
            _edit_runtime(app, form_weights=weights)
        assert app.trigger_sequence("flightSortie")
        if not tune_before_sequence:
            _edit_runtime(app, form_weights=weights)

        for _ in range(7):
            if not app.multiform.playing_sequence:
                break
            clock[0] += 10_000
            app._advance_manual(clock[0])

        assert not app.multiform.playing_sequence
        assert app._current_form() == app.catalog.default_form
        deadline = app.multiform.idle_exit_deadline_ms
        assert deadline is not None
        clock[0] = max(deadline, clock[0])
        assert app._try_due_form_switch(clock[0])
        assert app._current_form() == "bell"
    finally:
        app.shutdown()


@pytest.mark.parametrize(
    ("pet_id", "target"),
    [("ziling", "amethystDance"), ("songyu", "bell"), ("nangongwan", "moonlitRooftop")],
)
def test_form_rotation_weights_apply_to_peer_and_hub_with_safe_zero_fallback(
    qapp, monkeypatch, pet_id, target
):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id=pet_id, gaze_enabled=False, sound_enabled=False, form_switch_mode="instant"
    ))
    try:
        weights = {form.key: int(form.key == target) for form in app.catalog.forms}
        _edit_runtime(app, form_weights=weights)
        deadline = app.multiform.idle_exit_deadline_ms
        assert deadline is not None
        monkeypatch.setattr(app, "_now_ms", lambda: deadline)
        assert app._try_due_form_switch(deadline)
        assert app._current_form() == target

        due = app.multiform.idle_exit_deadline_ms
        assert due is not None
        assert not app._try_due_form_switch(due)
        assert app._current_form() == target
        app._request_form(app.catalog.default_form)
        assert app._current_form() == app.catalog.default_form

        _edit_runtime(app, form_weights=dict.fromkeys(weights, 0))
        assert not app.multiform.uses_weighted_rotation
        assert all(app.multiform.automatic_form_allowed(form) for form in weights)
    finally:
        app.shutdown()


def test_muting_playing_action_stops_only_its_sound_and_residents_use_same_audio_gate(
    qapp, qtbot, tmp_path, monkeypatch
):
    pet = _multiform_definition(tmp_path)
    has_audio = {"spell", "changeEnter", "foxResident", "changeExit", "finalPose"}
    pet = replace(pet, actions=tuple(
        replace(action, audio_path=tmp_path / f"{action.key}.wav") if action.key in has_audio else action
        for action in pet.actions
    ))
    audio = Mock(spec=ActionAudioPlayer)
    app = DesktopPetApplication(
        qapp,
        settings_store=MemorySettingsStore(AppSettings(
            pet_id=pet.pet_id, gaze_enabled=False,
            pet_overrides={pet.pet_id: PetOverrides(muted_actions=frozenset({"changeEnter"}))},
        )),
        startup_manager=FakeStartup(), tray_factory=FakeTray, hook_factory=FakeHook,
        pet_registry=_StaticPetRegistry(pet), audio_player=audio,
    )
    clock = [0]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        app.start()
        app.trigger_action("spell")
        qtbot.waitUntil(lambda: app.timeline.action == "spell")
        assert audio.play.call_args.args[0].name == "spell.wav"
        audio.reset_mock()

        _edit_runtime(app, muted_actions=frozenset({"changeEnter", "changeExit"}))
        audio.stop.assert_not_called()
        _edit_runtime(app, muted_actions=frozenset({"spell", "changeEnter", "changeExit"}))
        audio.stop.assert_called_once()
        assert app.current_action == "spell"
        audio.reset_mock()

        assert app.trigger_transformation("whiteFoxChange")
        assert app.current_action == "changeEnter"
        audio.play.assert_not_called()
        clock[0] = 200
        app._advance_manual(clock[0])
        assert app.current_action == "foxResident"
        assert audio.play.call_args.args[0].name == "foxResident.wav"
        audio.reset_mock()

        _edit_runtime(app, muted_actions=frozenset({"changeEnter"}))
        app._settings = replace(app.settings, sound_enabled=False)
        clock[0] = 300
        app._advance_manual(clock[0])
        assert app.current_action == "changeExit"
        audio.play.assert_not_called()

        app._hard_cancel_runtime()
        app._settings = replace(app.settings, sound_enabled=True)
        _edit_runtime(app, muted_actions=frozenset({"spell"}))
        audio.reset_mock()
        assert app.trigger_sequence("ritual")
        assert app.current_action == "spell"
        audio.play.assert_not_called()
        for time in (400, 500, 550):
            clock[0] = time
            app._advance_manual(time)
        assert app.current_action == "finalPose"
        assert audio.play.call_args.args[0].name == "finalPose.wav"
    finally:
        app.shutdown()


def test_ziling_burst_and_overlay_keep_animating_when_individually_muted(qapp, qtbot):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="ziling", gaze_enabled=False, sound_enabled=False, form_switch_mode="instant"
    ))
    audio = Mock(spec=ActionAudioPlayer)
    app._audio_player = audio
    try:
        app.start()
        app._settings = replace(app.settings, sound_enabled=True)
        _edit_runtime(app, muted_actions=frozenset({"burstLeft", "burstRight", "formShiftOverlay"}))
        app.trigger_action("burstRight")
        qtbot.waitUntil(lambda: app.timeline.action in {"burstLeft", "burstRight"})
        assert app.current_action in {"burstLeft", "burstRight"}
        assert app._motion.manual_burst_target is not None
        audio.play.assert_not_called()

        app.trigger_action("pipaCast")
        qtbot.waitUntil(lambda: app.timeline.action == "pipaCast")
        assert app.current_action == "pipaCast"
        assert audio.play.call_args.args[0].name == "audio_pipaCast.wav"
        audio.reset_mock()

        app._request_form("whiteForm")
        app._settings = replace(app.settings, form_switch_mode="transition")
        app._request_form("amethystDance")
        assert app.multiform.transition_overlay == ("whiteForm", "amethystDance")
        assert app.current_action == "formShiftOverlay"
        audio.play.assert_not_called()
    finally:
        app.shutdown()

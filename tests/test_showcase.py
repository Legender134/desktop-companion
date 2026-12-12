from dataclasses import replace

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionRole, PetFormTransitionEffect, PetStateActionChoice
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings

from app_support import _StaticPetRegistry, _controller
from multiform_app_support import _multiform_definition


_AREA = Rect(-300, -100, 1400, 850)
_START = Point(-290, 0)


@pytest.fixture
def showcase_app(qapp, tmp_path):
    definition = _multiform_definition(tmp_path)
    by_id = {action.action_id: action for action in definition.actions}

    def clip(key, source="qualitySpell", **options):
        return replace(by_id[source], key=key, action_id=key, label=key, **options)

    actions = (
        *(
            replace(action, takeoff_action="takeoff", land_action="land")
            if action.action_id in ("humanRight", "humanLeft") else action
            for action in definition.actions
        ),
        clip("takeoff"),
        clip("land"),
        clip("flashRight", role=ActionRole.BURST_MOVE, direction=1, travel_start_frame=0, travel_end_frame=1),
        clip("flashLeft", role=ActionRole.BURST_MOVE, direction=-1, travel_start_frame=0, travel_end_frame=1),
        clip("residentOnly", show_in_menu=False, autoplay_weight=3),
        clip("secret", show_in_menu=False),
        clip("voiceOnly", speaking_only=True),
        clip("optOut", include_in_showcase=False),
        clip("otherEnter"),
        clip("otherExit"),
        clip("overlay"),
    )
    human, fox, other = definition.forms
    human = replace(
        human, allow_wander=True, burst_right_action="flashRight", burst_left_action="flashLeft",
        interaction_actions=(
            "spell", "takeoff", "land", "changeEnter", "changeExit", "secret", "voiceOnly", "optOut", "spell",
        ),
    )
    fox = replace(
        fox, allow_wander=False, burst_right_action="flashRight", burst_left_action="flashLeft",
    )
    other = replace(other, allow_wander=False, interaction_actions=("qualitySpell",))
    fox_change, other_change = definition.transformations
    fox_change = replace(fox_change, resident_actions=(
        PetStateActionChoice("foxResident", 1), PetStateActionChoice("residentOnly", 1),
    ))
    other_change = replace(
        other_change, enter_action="otherEnter", exit_action="otherExit", resident_actions=(),
    )
    definition = replace(
        definition, actions=actions, forms=(fox, human, other), transformations=(fox_change, other_change),
    )
    shiyi = PetRegistry(resource_root() / "pets", None).refresh().by_id("shiyi")
    app, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id=definition.pet_id, gaze_enabled=False, wander_enabled=False,
            auto_form_switch_enabled=False,
        ),
        pet_registry=_StaticPetRegistry(definition, shiyi),
    )
    clock = [0]
    app._now_ms = lambda: clock[0]
    app._current_screen_area = lambda: _AREA
    app._move_window(_START)

    def tick():
        clock[0] += 50
        app._animation_tick()

    try:
        yield app, tick
    finally:
        app.shutdown()


def _advance_until(app, tick, action):
    for _ in range(250):
        if app.timeline.action == action:
            return
        assert app._showcase_active
        tick()
    pytest.fail(f"Showcase did not reach {action}")


def test_showcase_visits_default_first_then_each_form_and_returns_to_idle(showcase_app):
    app, tick = showcase_app
    app.multiform.request_form("whiteFox", now_ms=0, hold_form=True, switch_mode="instant")
    assert app.catalog.form_keys == ("whiteFox", "human", "fullHuman")
    app.dispatch_menu(MenuCommand("showcase"))
    phases = []
    for _ in range(250):
        entry = (app._current_form(), app.timeline.action)
        if not phases or phases[-1][:2] != entry:
            phases.append((*entry, app._pet_position().x))
        if not app._showcase_active:
            break
        tick()
        body = app.window.body_global_rect()
        assert _AREA.x <= body.left() <= body.right() <= _AREA.x + _AREA.width
        assert _AREA.y <= body.top() <= body.bottom() <= _AREA.y + _AREA.height

    assert [entry[:2] for entry in phases] == [
        ("whiteFox", "changeExit"),
        ("human", "spell"),
        ("human", "takeoff"),
        ("human", "humanRight"),
        ("human", "land"),
        ("human", "flashRight"),
        ("human", "changeEnter"),
        ("whiteFox", "foxResident"),
        ("whiteFox", "residentOnly"),
        ("whiteFox", "changeExit"),
        ("human", "otherEnter"),
        ("fullHuman", "qualitySpell"),
        ("fullHuman", "otherExit"),
        ("human", "humanIdle"),
    ]
    flight = phases[4][2] - phases[3][2]
    burst = phases[6][2] - phases[5][2]
    assert flight == pytest.approx(315, abs=1)
    assert burst == pytest.approx(840, abs=1)
    assert app.wander_target is None
    assert app._pending_playback is None
    assert app.behavior.mode is BehaviorMode.IDLE


@pytest.mark.parametrize("command", ["press", "drag", "action", "form", "look", "pet", "shutdown"])
def test_showcase_interruptions_clear_movement_and_transition_state(showcase_app, command):
    app, tick = showcase_app
    app.start_showcase()
    if command in {"form", "look"}:
        _advance_until(app, tick, "changeEnter")
        assert app.multiform.playing_form_switch
    elif command == "action":
        _advance_until(app, tick, "flashRight")
        tick()
        tick()
        assert app.wander_target is not None
    else:
        _advance_until(app, tick, "humanRight")
        tick()
        assert app.wander_target is not None

    if command == "press":
        center = app.window.body_global_rect().center().toPoint() - app.window.pos()
        QTest.mousePress(app.window, Qt.MouseButton.LeftButton, pos=center)
    elif command == "drag":
        app._begin_drag()
    elif command == "action":
        app.dispatch_menu(MenuCommand("action", "spell"))
    elif command == "form":
        app.dispatch_menu(MenuCommand("form", "human"))
    elif command == "look":
        app.dispatch_menu(MenuCommand("look", 0.0))
    elif command == "pet":
        app.dispatch_menu(MenuCommand("pet", "shiyi"))
        assert app.catalog.pet_id == "shiyi"
    else:
        app.shutdown()

    assert not app._showcase_active
    assert not app.multiform.playing_form_switch
    assert app.wander_target is None
    assert app._motion.phase is None
    assert app._motion.manual_burst_target is None
    assert app._pending_playback is None
    assert not app.wander_timer.isActive()
    x = app._pet_position().x
    for _ in range(10):
        tick()
    assert app._pet_position().x == x
    if command == "drag":
        app._finish_drag(QPoint(round(x), 0))


def test_showcase_cancels_a_pending_clip_preload(showcase_app, monkeypatch):
    app, tick = showcase_app
    monkeypatch.setattr(app.catalog, "needs_async_preload", lambda *args: True)
    requests = []
    monkeypatch.setattr(app._preloader, "request", lambda decode, payload, **kw: requests.append(payload))
    app.start_showcase()
    generation = app._preloader.generation
    assert app._pending_action == "spell"
    app.window.body_pressed.emit()
    app._on_preload_finished(generation, requests[0], None)
    tick()
    assert not app._showcase_active
    assert app._pending_playback is None
    assert app.timeline.action == "humanIdle"


@pytest.mark.parametrize("mode", ["active", "always"])
def test_live_gaze_tracks_cursor_without_interrupting_any_showcase_motion(showcase_app, mode):
    app, tick = showcase_app
    pet = app.primary_instance
    app._settings = replace(app._settings, gaze_enabled=True, gaze_mode=mode, wander_enabled=True)
    pet.behavior.set_wander_enabled(True)
    app.start_showcase()
    seen = set()
    for index in range(250):
        if not pet._showcase_active:
            break
        target = pet.wander_target
        cursor = QPoint(40 + index, 200)
        pet.playback.gaze_tick(pet, cursor, lambda *args, **kwargs: pytest.fail("unexpected gaze pose"))
        assert pet.hover_snapshot.cursor_x == cursor.x()
        assert pet._last_cursor_position == cursor and pet._last_cursor_move_ms == pet._now_ms()
        assert pet.wander_target == target and not pet._live_gaze_active
        if target is not None:
            seen.add(pet.timeline.action)
        tick()
    assert seen == {"takeoff", "humanRight", "land", "flashRight"}
    assert not pet._showcase_active and pet.wander_target is None
    assert pet.wander_timer.isActive() and pet.behavior.mode is BehaviorMode.WANDER
    pet.playback.gaze_tick(pet, QPoint(600, 200), lambda *args, **kwargs: 90.0)
    assert pet.behavior.mode is BehaviorMode.GAZE


@pytest.mark.parametrize("action", ["takeoff", "humanRight", "land", "flashRight"])
def test_enabling_wander_during_showcase_preserves_movement_after_broadcast(showcase_app, action):
    app, tick = showcase_app
    pet = app.primary_instance
    other = app.spawn_pet("shiyi", focus=False)
    pet.start_showcase()
    _advance_until(app, tick, action)
    target = pet.wander_target
    phase = pet._motion.phase
    assert target is not None and phase is not None
    app.dispatch_menu(MenuCommand("toggle", True, "wander_enabled", instance_id=other.instance_id))
    assert pet._showcase_active and pet.wander_target == target and pet._motion.phase == phase
    assert pet.behavior.wander_enabled and other.behavior.wander_enabled
    assert other.wander_timer.isActive() and not pet.wander_timer.isActive()

    visited = {action}
    for _ in range(250):
        if not pet._showcase_active:
            break
        tick()
        visited.add(pet.timeline.action)
    assert "flashRight" in visited and "qualitySpell" in visited
    assert not pet._showcase_active and pet.wander_target is None
    assert pet.wander_timer.isActive() and pet.behavior.mode is BehaviorMode.WANDER

    pet.start_showcase()
    _advance_until(app, tick, "takeoff")
    app.dispatch_menu(MenuCommand("toggle", False, "wander_enabled", instance_id=other.instance_id))
    assert not pet._showcase_active and pet.wander_target is None
    assert not pet.wander_timer.isActive() and not other.wander_timer.isActive()


@pytest.fixture
def painted_showcase_app(showcase_app, qapp):
    app, tick = showcase_app
    app.window.show()
    qapp.processEvents()

    def paint_tick():
        tick()
        qapp.processEvents()

    return app, paint_tick


def test_showcase_preserves_settings_and_wallpaper_until_final_frame(painted_showcase_app, qapp):
    app, tick = painted_showcase_app
    pet = app.primary_instance
    app._settings = replace(app._settings, form_switch_mode="instant")
    app.dispatch_menu(MenuCommand("form", "whiteFox"))
    qapp.processEvents()
    previous = pet.committed_context
    assert previous == (pet.pet_id, "whiteFox", pet.generation)
    changes = []
    pet.contextCommitted.connect(lambda *args: changes.append(args))
    app.start_showcase()
    visited = set()
    for _ in range(250):
        if not pet._showcase_active:
            break
        visited.add(pet.stable_form_id)
        assert app.settings.instances[pet.instance_id].form_id == "whiteFox"
        assert pet._wallpaper_form == "whiteFox" and pet.committed_context == previous
        assert not changes
        tick()
    assert visited == {"human", "whiteFox", "fullHuman"}
    assert not pet._showcase_active and pet.timeline.action == "humanIdle"
    assert app.settings.instances[pet.instance_id].form_id == pet._wallpaper_form == "human"
    assert changes == [(pet.instance_id, pet.pet_id, "human", pet.generation)]
    assert not app._wallpaper_context_is_current(pet.instance_id, *previous)


@pytest.mark.parametrize(("intent", "expected"), [
    ("left", "whiteFox"), ("right", "whiteFox"), ("drag", "human"),
    ("action", "whiteFox"), ("form", "fullHuman"), ("same_frame", "whiteFox"),
])
def test_showcase_interrupt_commits_only_stable_result(painted_showcase_app, monkeypatch, qapp, intent, expected):
    app, tick = painted_showcase_app
    pet = app.primary_instance
    app._settings = replace(app._settings, form_switch_mode="instant")
    changes, saves = [], []
    pet.contextCommitted.connect(lambda *args: changes.append(args))
    original = app.update_instance_settings

    def track_form(instance_id, **kwargs):
        if "form_id" in kwargs:
            saves.append(kwargs["form_id"])
        original(instance_id, **kwargs)

    monkeypatch.setattr(app, "update_instance_settings", track_form)
    app.start_showcase()
    _advance_until(app, tick, "foxResident")
    assert not changes and not saves
    if intent in ("left", "right", "drag"):
        monkeypatch.setattr(pet.ui, "open_popover", lambda *args: None)
        button = Qt.MouseButton.RightButton if intent == "right" else Qt.MouseButton.LeftButton
        pos = pet.window._scaled_body_rect.center().toPoint()
        QTest.mousePress(pet.window, button, pos=pos)
        if intent == "drag":
            assert not changes and not saves
            pos += QPoint(32, 0)
            QTest.mouseMove(pet.window, pos)
            assert pet.behavior.mode is BehaviorMode.DRAGGING
        QTest.mouseRelease(pet.window, button, pos=pos)
    elif intent == "same_frame":
        frame = pet.window.current_frame
        assert pet._cancel_showcase()
        pet._show_frame(frame)
    else:
        app.dispatch_menu(MenuCommand(intent, "foxResident" if intent == "action" else expected))
    assert not pet._showcase_active
    for _ in range(3):
        pet._show_frame(pet.window.current_frame)
    qapp.processEvents()
    assert pet.stable_form_id == pet._wallpaper_form == expected
    assert (app.settings.instances[pet.instance_id].form_id or pet.catalog.default_form) == expected
    assert pet.committed_context == (pet.pet_id, expected, pet.generation)
    assert saves == ([] if expected == "human" else [expected])
    assert changes == ([] if not saves else [(pet.instance_id, *pet.committed_context)])


@pytest.mark.parametrize("outcome", ["present", "replace", "invalidate"])
def test_retained_form_waits_for_the_actual_presentation(painted_showcase_app, qapp, outcome):
    app, tick = painted_showcase_app
    pet = app.primary_instance
    app.start_showcase()
    _advance_until(app, tick, "foxResident")
    previous = pet.committed_context
    previous_record = app.settings.instances[pet.instance_id]
    assert pet._cancel_showcase()
    with pet.window.presentation_tick():
        pet._show_frame(pet.catalog.rendered_frame("foxIdle", 0))
        assert pet.window.frame_pending
        assert pet.committed_context == previous and app.settings.instances[pet.instance_id] == previous_record
        if outcome == "replace":
            pet._show_frame(pet.catalog.rendered_frame("humanIdle", 0))
        elif outcome == "invalidate":
            pet.bump_generation()
    qapp.processEvents()
    if outcome == "present":
        assert pet.committed_context == (pet.pet_id, "whiteFox", pet.generation)
        assert app.settings.instances[pet.instance_id].form_id == "whiteFox"
    else:
        assert pet.committed_context == previous and app.settings.instances[pet.instance_id] == previous_record


def test_shutdown_in_showcase_reopens_the_previous_committed_form(painted_showcase_app, qapp):
    app, tick = painted_showcase_app
    app._settings = replace(app._settings, form_switch_mode="instant")
    app.dispatch_menu(MenuCommand("form", "whiteFox"))
    qapp.processEvents()
    app.start_showcase()
    _advance_until(app, tick, "qualitySpell")
    assert app.stable_form_id == "fullHuman"
    app.shutdown()
    saved = app.settings_store.saved[-1]
    assert saved.instances[saved.primary_instance_id].form_id == "whiteFox"
    restored, *_ = _controller(qapp, settings=saved, pet_registry=app.pet_registry)
    try:
        restored.start()
        qapp.processEvents()
        assert restored.stable_form_id == "whiteFox" and restored.timeline.action == "foxIdle"
        assert restored.primary_instance.committed_context == (restored.pet_id, "whiteFox", restored.generation)
    finally:
        restored.shutdown()


@pytest.mark.parametrize("path", ["direct", "overlay", "instant"])
def test_showcase_form_switch_uses_authored_path_or_falls_back(showcase_app, path):
    app, tick = showcase_app
    controller = app.multiform
    if path == "direct":
        to_other = next(change for change in app.catalog.transformations if change.to_form == "fullHuman")
        controller._transformations_by_pair[("whiteFox", "fullHuman")] = replace(to_other, from_form="whiteFox")
    else:
        controller._transformations_by_pair.clear()
        if path == "overlay":
            effect = PetFormTransitionEffect("overlay", swap_frame=1)
            controller._form_transition_effect = app.catalog.form_transition_effect = effect

    app.start_showcase()
    if path == "overlay":
        _advance_until(app, tick, "overlay")
        assert controller.transition_overlay == ("human", "whiteFox")
    _advance_until(app, tick, "residentOnly")
    for _ in range(5):
        tick()
    expected = "qualitySpell" if path == "instant" else "otherEnter" if path == "direct" else "overlay"
    assert app.timeline.action == expected

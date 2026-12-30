from dataclasses import replace
from PySide6.QtCore import QPoint
from unittest.mock import Mock

import pytest

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId, PetSequenceDefinition, PetSequenceStep
from shiyi_desktop_pet.settings import AppSettings, CURRENT_SCHEMA_VERSION, SettingsStore

from app_support import _StaticPetRegistry, _controller
from multiform_app_support import _multiform_controller, _multiform_definition


def _finish_clip(app, clock):
    spec = app.catalog.spec(app.current_action)
    duration = spec.cycle_ms * (spec.loops or 1) + spec.hold_ms
    clock[0] = app.timeline.started_ms + duration
    app._advance_manual(clock[0])


@pytest.fixture
def resident_songyu(qapp, monkeypatch):
    apps = []

    def create(*, switch_mode="instant"):
        app, *_ = _controller(qapp, settings=AppSettings(
            pet_id="songyu",
            form_switch_mode=switch_mode,
            gaze_enabled=False,
            sound_enabled=False,
        ))
        apps.append(app)
        clock = [0]
        monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
        monkeypatch.setattr(app, "_current_screen_area", lambda: Rect(0, 0, 1600, 900))
        app._move_window(Point(520, 220))
        app.dispatch_menu(MenuCommand("transformation", "enterGuzheng"))
        _finish_clip(app, clock)
        assert app.multiform.current_form == "guzheng"
        assert app.current_action == "guzhengPlay"
        assert app.multiform.busy
        return app, clock

    yield create
    for app in apps:
        app.shutdown()


def test_form_switch_mode_settings_remain_compatible_with_schema_7(tmp_path):
    path = tmp_path / "pet.ini"
    store = SettingsStore(path)
    assert AppSettings().form_switch_mode == store.load().form_switch_mode == "transition"

    path.write_text("[settings]\nschema_version = 7\nui_theme = dark\n", encoding="utf8")
    assert store.load().form_switch_mode == "transition"
    store.save(replace(store.load(), form_switch_mode="instant"))
    saved_bytes = path.read_bytes()
    assert store.load().form_switch_mode == "instant"
    assert path.read_bytes() == saved_bytes
    store.save(replace(store.load(), form_switch_mode="transition"))
    assert store.load().form_switch_mode == "transition"
    assert store.load().schema_version == CURRENT_SCHEMA_VERSION == 11
    assert store.load().ui_theme == "dark"

    invalid = path.read_text(encoding="utf8").replace("transition", "unsupported")
    path.write_text(invalid, encoding="utf8")
    assert store.load().form_switch_mode == "transition"
    assert store.load().ui_theme == "dark"
    store.save(AppSettings(form_switch_mode="unsupported"))
    assert store.load().form_switch_mode == "transition"


def test_form_switch_mode_dispatch_persists_without_interrupting_wander(qapp, monkeypatch):
    app, store, *_ = _controller(qapp, settings=AppSettings(wander_enabled=True))
    try:
        interrupt = Mock(wraps=app._interrupt_wander)
        monkeypatch.setattr(app, "_interrupt_wander", interrupt)
        app.dispatch_menu(MenuCommand("form_switch_mode", "transition"))
        assert app.settings.form_switch_mode == store.saved[-1].form_switch_mode == "transition"
        interrupt.assert_not_called()
        with pytest.raises(ValueError, match="unsupported form switch mode"):
            app.dispatch_menu(MenuCommand("form_switch_mode", "unsupported"))
        assert app.settings.form_switch_mode == "transition"
    finally:
        app.shutdown()


@pytest.mark.parametrize(
    ("kind", "value", "form", "action", "idle"),
    [
        ("form", "bell", "bell", "bellIdle", "bellIdle"),
        ("form", "default", "default", "idle", "idle"),
        ("sequence", "flightSortie", "default", "takeoffRight", "idle"),
        ("action", "blowTea", "default", "blowTea", "idle"),
        ("action", "bellWave", "bell", "bellWave", "bellIdle"),
        ("transformation", "enterBell", "bell", "summonBell", "bellIdle"),
    ],
)
def test_instant_cross_form_commands_start_target_from_resident(
    resident_songyu, kind, value, form, action, idle
):
    app, clock = resident_songyu()
    app.dispatch_menu(MenuCommand(kind, value))

    assert app.multiform.current_form == form
    assert app.timeline.action == action
    assert app.timeline.started_ms == clock[0]
    assert not app.multiform.exit_requested
    assert app.multiform._pending is None
    assert app.window.current_frame.identity == app.catalog.rendered_frames(action)[0].identity

    if kind == "sequence":
        for _ in range(4):
            _finish_clip(app, clock)
    elif action != idle:
        _finish_clip(app, clock)
    assert app.multiform.current_form == form
    assert app.current_action == idle
    assert not app.multiform.busy
    if form == "bell":
        deadline = app.multiform.idle_exit_deadline_ms
        change = app.multiform.current_transformation
        assert change.min_duration_ms <= deadline - clock[0] <= change.max_duration_ms


@pytest.mark.parametrize(
    ("kind", "value", "targets", "final_form"),
    [
        ("form", "bell", ["summonBell"], "bell"),
        ("form", "default", [], "default"),
        ("sequence", "flightSortie",
         ["takeoffRight", "flightCruiseRight", "flightCruiseRight", "landRight"], "default"),
        ("action", "blowTea", ["blowTea"], "default"),
        ("action", "bellWave", ["summonBell", "bellWave"], "bell"),
    ],
)
def test_transition_cross_form_commands_use_early_resident_exit(
    resident_songyu, kind, value, targets, final_form
):
    app, clock = resident_songyu(switch_mode="transition")
    resident_start = clock[0]
    app.dispatch_menu(MenuCommand(kind, value))

    assert app.multiform.exit_requested
    assert app.multiform.current_form == "guzheng"
    assert app.current_action == "dismissGuzheng"
    assert app.timeline.started_ms == resident_start
    _finish_clip(app, clock)

    for action in targets:
        assert app.timeline.action == action
        _finish_clip(app, clock)
    assert app.multiform.current_form == final_form
    assert app.current_action == app.catalog.idle_action_for(final_form)
    assert not app.multiform.busy


@pytest.mark.parametrize("switch_mode", ["instant", "transition"])
def test_direct_manual_sequence_uses_the_switch_mode_from_residence(resident_songyu, switch_mode):
    app, clock = resident_songyu(switch_mode=switch_mode)

    assert app.trigger_sequence("flightSortie")

    if switch_mode == "transition":
        assert app.current_action == "dismissGuzheng"
        _finish_clip(app, clock)
    assert app.multiform.current_form == app.catalog.default_form
    assert app.current_action == "takeoffRight"


def test_locked_cross_form_action_and_pill_stay_in_the_selected_form(qapp, monkeypatch):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="songyu", gaze_enabled=False, sound_enabled=False,
        auto_form_switch_enabled=False, autonomous_actions_enabled=False, form_switch_mode="instant",
    ))
    clock = [50_000]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        app.dispatch_menu(MenuCommand("form", "guzheng"))
        assert app.multiform.current_form == "guzheng"
        assert app.current_action == "guzhengIdle"
        assert not app.multiform.busy
        app.trigger_action("bellWave", manual=True)
        assert app.multiform.current_form == "bell"
        assert app.current_action == "bellWave"
        _finish_clip(app, clock)
        clock[0] += 600_000
        app._autonomous_timeout()
        assert app.current_action == "bellIdle"
        assert app.multiform.current_form == "bell"
        assert not app.multiform.busy
        assert app.multiform._hold_form
        assert app.multiform.idle_exit_deadline_ms is None
    finally:
        app.shutdown()


def test_instant_default_pill_clears_old_playback_and_refreshes_hover(resident_songyu, monkeypatch):
    app, _ = resident_songyu()
    stop_audio = Mock(wraps=app._audio_player.stop)
    monkeypatch.setattr(app._audio_player, "stop", stop_audio)
    app._fixed_look_degrees = 90
    app._live_gaze_active = True
    app.behavior.request_gaze(90)
    old_hover = app.hover_snapshot

    app.dispatch_menu(MenuCommand("form", app.catalog.default_form))

    stop_audio.assert_called()
    assert app._fixed_look_degrees is None and not app._live_gaze_active
    assert app.behavior.gaze_degrees is None
    assert app.hover_snapshot is not old_hover
    frame = app.catalog.rendered_frames(app.catalog.idle_action)[0]
    snapshot = app.hover_snapshot
    assert snapshot.alpha == b"" and snapshot.width == frame.body_image.width()
    assert snapshot.hit_test() == app.window.body_hit_test(app.window.mapFromGlobal(QPoint(int(snapshot.cursor_x), int(snapshot.cursor_y))))


def test_active_and_entering_pill_reselection_preserves_transition(resident_songyu):
    app, clock = resident_songyu(switch_mode="transition")
    app.dispatch_menu(MenuCommand("form", "bell"))
    app.dispatch_menu(MenuCommand("form", "guzheng"))
    assert app.current_action == "dismissGuzheng"
    _finish_clip(app, clock)
    assert app.current_action == "summonBell"
    app.dispatch_menu(MenuCommand("form", "bell"))
    _finish_clip(app, clock)
    assert app.multiform.current_form == "bell"
    assert app.current_action == "bellIdle"


def test_interrupted_cross_form_action_still_arms_idle_residence(resident_songyu):
    app, clock = resident_songyu()
    app.trigger_action("bellWave")
    clock[0] += 100
    app.trigger_action("bellTakeoffRight")
    assert app.multiform.current_form == "bell"
    assert app.current_action == "bellTakeoffRight"
    _finish_clip(app, clock)
    assert app.current_action == "bellIdle"
    assert app.multiform.idle_exit_deadline_ms > clock[0]


def test_random_action_uses_the_current_resident_forms_pool(resident_songyu):
    app, clock = resident_songyu()
    clock[0] += app.catalog.definition("guzhengPlay").cooldown_ms
    app.trigger_action(ActionId.RANDOM)
    assert app.multiform.current_form == "guzheng"
    assert app.current_action == "guzhengPlay"
    _finish_clip(app, clock)
    assert app.multiform.current_form == "guzheng"
    assert app.current_action == "guzhengIdle"


def test_selected_form_exits_on_manifest_deadline_independently_of_autoplay_buckets(qapp, monkeypatch):
    form = "moonlitRooftop"
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="nangongwan", gaze_enabled=False, sound_enabled=False, autonomous_actions_enabled=False,
        form_switch_mode="instant",
    ))
    clock = [500]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        assert not app.form_autoplay.candidates
        app.dispatch_menu(MenuCommand("form", form))
        assert app.current_action == app.catalog.idle_action_for(form)
        deadline = app.multiform.idle_exit_deadline_ms
        assert app.autonomous_timer.interval() == deadline - clock[0]
        clock[0] = deadline - 1
        app._autonomous_timeout()
        assert app.current_action == app.catalog.idle_action_for(form)
        clock[0] = deadline
        app._autonomous_timeout()
        assert app.current_action == "rooftopExit"
        _finish_clip(app, clock)
        assert app.multiform.current_form == app.catalog.default_form
        assert app.behavior.mode is BehaviorMode.IDLE
    finally:
        app.shutdown()


def test_shared_burst_actions_keep_the_current_eligible_form(resident_songyu):
    app, _ = resident_songyu()
    catalog = app.catalog
    assert catalog.form_for_action("burstRight", "bell") == "bell"
    assert catalog.form_for_action("burstRight", "guzheng") == catalog.default_form
    assert catalog.form_for_action("bellTakeoffLeft", "guzheng") == "bell"


def test_nondefault_named_base_and_same_form_click_use_catalog_roles(qapp, tmp_path):
    app, *_ = _multiform_controller(qapp, tmp_path, settings=AppSettings(
        pet_id="runtime-forms", form_switch_mode="instant",
    ))
    try:
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        assert app.multiform.current_form == "whiteFox"
        assert app.current_action == "foxIdle"
        app.dispatch_menu(MenuCommand("form", "human"))
        assert app.multiform.current_form == app.catalog.default_form == "human"
        assert app.current_action == "humanIdle"
        started_ms = app.timeline.started_ms
        app.dispatch_menu(MenuCommand("form", "human"))
        assert app.timeline.started_ms == started_ms
    finally:
        app.shutdown()


@pytest.fixture
def third_party_forms(qapp, tmp_path, monkeypatch):
    definition = _multiform_definition(tmp_path)
    routine = PetSequenceDefinition(
        "longRoutine", "Long routine", True,
        (
            PetSequenceStep("spell", 1, 0, "whiteFox", False),
            PetSequenceStep("qualitySpell", 1, 0, None, False),
            PetSequenceStep("foxResident", 1, 0, "fullHuman", True),
            PetSequenceStep("finalPose", 1, 0, "human", True),
        ),
    )
    definition = replace(definition, sequences=(*definition.sequences, routine))
    app, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id=definition.pet_id, gaze_enabled=False, sound_enabled=False,
            auto_form_switch_enabled=False, form_switch_mode="transition",
        ),
        pet_registry=_StaticPetRegistry(definition),
    )
    clock = [0]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    try:
        yield app, clock
    finally:
        app.shutdown()


@pytest.mark.parametrize(
    ("menu_command", "followup", "final_form"),
    [
        (MenuCommand("form", "human"), ["changeExit"], "human"),
        (MenuCommand("action", "spell", "fullHuman"), ["spell"], "fullHuman"),
        (MenuCommand("action", "foxResident", "whiteFox"),
         ["changeExit", "changeEnter", "foxResident"], "whiteFox"),
        (MenuCommand("sequence", "leaveAsFox"), ["changeExit", "finalPose"], "whiteFox"),
    ],
)
def test_transition_requests_cut_a_third_party_sequence_at_the_first_safe_stop(
    third_party_forms, menu_command, followup, final_form
):
    app, clock = third_party_forms
    app.dispatch_menu(MenuCommand("sequence", "longRoutine"))
    _finish_clip(app, clock)
    assert app.multiform.current_form == "whiteFox"
    assert app.current_action == "qualitySpell"

    app.dispatch_menu(menu_command)
    assert app.multiform.exit_requested
    assert app.current_action == "qualitySpell"
    _finish_clip(app, clock)
    assert app.multiform.current_form == "whiteFox"
    assert app.current_action == "foxResident"
    _finish_clip(app, clock)

    assert app.multiform.current_form == "fullHuman"
    for action in followup:
        assert app.current_action == action
        _finish_clip(app, clock)
    assert app.multiform.current_form == final_form
    assert app.current_action == app.catalog.idle_action_for(final_form)
    assert not app.multiform.busy


@pytest.mark.parametrize("restore", [False, True])
def test_safe_stop_preserves_legacy_queue_and_explicit_restore(third_party_forms, restore):
    app, clock = third_party_forms
    app.dispatch_menu(MenuCommand("sequence", "longRoutine"))
    _finish_clip(app, clock)

    if restore:
        app.dispatch_menu(MenuCommand("form", "human"))
        app.dispatch_menu(MenuCommand("restore_form"))
    else:
        assert not app.trigger_transformation("whiteFoxChange")

    _finish_clip(app, clock)
    _finish_clip(app, clock)
    if restore:
        assert app.current_action == "humanIdle"
        assert app.multiform.current_form == "human"
        assert not app.multiform.busy
    else:
        assert app.current_action == "finalPose"
        assert app.multiform.current_form == "fullHuman"
        _finish_clip(app, clock)
        assert app.current_action == "changeEnter"


@pytest.mark.parametrize("switch_mode", ["instant", "transition"])
def test_shared_action_honors_explicit_group_but_bare_action_keeps_form(
    third_party_forms, switch_mode
):
    app, clock = third_party_forms
    app.dispatch_menu(MenuCommand("form_switch_mode", switch_mode))
    assert app.catalog.forms_for_action("spell") == ("human", "fullHuman")
    with pytest.raises(ValueError, match="action spell does not belong to form whiteFox"):
        app.dispatch_menu(MenuCommand("action", "spell", "whiteFox"))
    assert app.multiform.current_form == "human"
    assert app.current_action == "humanIdle"

    app.dispatch_menu(MenuCommand("action", "spell", "fullHuman"))
    if switch_mode == "transition":
        assert app.current_action == "changeEnter"
        _finish_clip(app, clock)
    assert app.multiform.current_form == "fullHuman"
    assert app.current_action == "spell"
    _finish_clip(app, clock)
    app.dispatch_menu(MenuCommand("action", "spell"))
    assert app.multiform.current_form == "fullHuman"
    assert app.current_action == "spell"


@pytest.mark.parametrize("cached", [False, True])
def test_uhd_form_opens_at_the_first_visible_cell_not_the_request_time(qapp, monkeypatch, cached):
    app, *_ = _controller(qapp, settings=AppSettings(
        pet_id="songyu", form_switch_mode="instant", gaze_enabled=False, sound_enabled=False,
    ))
    try:
        pet = app.primary_instance
        clock = [5000]
        monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
        pet._show_action_frame("idle", 0, synchronous=True)
        old = pet.window.current_frame
        assert old and old.identity[1] == "idle"
        monkeypatch.setattr(pet, "_started", True)
        monkeypatch.setattr(pet.catalog, "pack_tier", "uhd")
        monkeypatch.setattr(pet.catalog, "streams_action", lambda action: action == "bellIdle")
        monkeypatch.setattr(pet.window, "can_resume_idle", lambda action, quality: cached)
        opening = Mock()
        monkeypatch.setattr(pet, "_start_when_ready", opening)
        pet._request_form("bell")
        assert opening.call_count == 1 and opening.call_args.args[0] == "bellIdle"
        assert opening.call_args.kwargs["allow_video_opening"] is cached
        assert pet.window.current_frame is old
        clock[0] += 230
        monkeypatch.setattr(pet.catalog, "streams_action", lambda action: False)
        opening.call_args.args[2]()
        assert app.timeline.action == "bellIdle" and app.timeline.started_ms == clock[0]
        assert pet.window.current_frame.identity[1:4] == ("bellIdle", "full", 0)
    finally:
        app.shutdown()

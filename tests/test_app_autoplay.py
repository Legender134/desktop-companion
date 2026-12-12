from dataclasses import replace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, Qt

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.audio_arbitration import MusicOwner
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.settings import AppSettings

from app_support import _controller, _grouped_catalog, _progressive_catalog
from multiform_app_support import _multiform_controller


def test_weighted_random_actions_never_move_or_repeat_immediately(qapp):
    controller, _, _, _, _ = _controller(qapp)
    try:
        chosen = [controller._choose_random_action() for _ in range(30)]

        assert all(action not in {ActionId.RUN_LEFT, ActionId.RUN_RIGHT} for action in chosen)
        assert all(left != right for left, right in zip(chosen, chosen[1:]))
    finally:
        controller.shutdown()


def test_weighted_random_actions_do_not_repeat_a_nonempty_autoplay_group(qapp):
    class PickLast:
        @staticmethod
        def randint(lower, upper):
            del lower
            return upper

    controller, _, _, _, _ = _controller(qapp, catalog_factory=_grouped_catalog)
    try:
        controller._rng = PickLast()
        controller._last_random_group = "spell"

        assert controller._choose_random_action() == "daily"
        assert controller._last_random_group is None
        assert controller._choose_random_action() == "spellB"
        assert controller._last_random_group == "spell"
        assert controller._choose_random_action() == "daily"
    finally:
        controller.shutdown()


def test_autonomous_actions_wait_randomly_without_gaze_and_respect_toggle(qapp):
    settings = replace(AppSettings(), gaze_enabled=False)
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.start(startup=True)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    controller._now_ms = lambda: 0
    controller._autonomous_not_before_ms = 0

    controller._schedule_autonomous()
    assert 15_000 <= controller._autonomous_not_before_ms <= 35_000
    assert controller.autonomous_timer.isActive()

    controller.dispatch_menu(
        MenuCommand("toggle", False, "autonomous_actions_enabled")
    )
    assert not controller.settings.autonomous_actions_enabled
    assert not controller.autonomous_timer.isActive()
    controller._autonomous_timeout()
    assert controller.current_action == ActionId.IDLE
    controller.shutdown()


def test_single_form_showcase_plays_interactions_and_travels(qapp):
    controller, *_ = _controller(qapp)
    try:
        clock = [0]
        controller._now_ms = lambda: clock[0]
        controller._current_screen_area = lambda: Rect(0, 0, 1200, 800)
        controller._move_window(Point(0, 0))
        controller.dispatch_menu(MenuCommand("showcase"))
        for action in controller.catalog.showcase_actions():
            assert controller.current_action is action
            clock[0] += 100_000
            controller._animation_tick()

        assert controller.wander_target is not None
        for _ in range(100):
            if not controller._showcase_active:
                break
            clock[0] += 100
            controller._animation_tick()
        assert controller.current_action == ActionId.IDLE
        assert not controller._showcase_active
        assert controller._pet_position().x > 0
    finally:
        controller.shutdown()


def test_complete_showcase_ends_cleanly_and_can_be_interrupted(qapp):
    settings = replace(
        AppSettings(),
        pet_id="nangongwan",
        gaze_enabled=False,
        wander_enabled=True,
    )
    controller, _, _, _, _ = _controller(
        qapp,
        settings=settings,
        catalog_factory=lambda: AnimationCatalog.load_pet("nangongwan"),
    )
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.wander_timer.stop()
    controller.autonomous_timer.stop()
    now = [1_000]
    controller._now_ms = lambda: now[0]

    controller.dispatch_menu(MenuCommand("action", "completeShowcase"))
    assert controller.current_action == "completeShowcase"
    assert controller.behavior.mode is BehaviorMode.MANUAL_ACTION

    now[0] = 83_432
    controller._advance_manual(now[0])
    assert controller.current_action == "completeShowcase"

    now[0] = 83_433
    controller._advance_manual(now[0])
    assert controller.current_action == controller.catalog.idle_action
    assert controller.behavior.mode is BehaviorMode.WANDER

    now[0] = 100_000
    controller.dispatch_menu(MenuCommand("action", "completeShowcase"))
    now[0] += 500
    controller.dispatch_menu(MenuCommand("action", "offerVeil"))
    assert controller.current_action == "offerVeil"

    controller.trigger_action(controller.catalog.idle_action)
    assert controller.current_action == controller.catalog.idle_action
    assert controller.behavior.mode is BehaviorMode.WANDER
    controller.shutdown()


def test_form_autoplay_consumes_deadline_only_after_accepted_offer(
    qapp, tmp_path, monkeypatch
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [100]
    controller._now_ms = lambda: now[0]
    scheduler = controller.form_autoplay
    assert scheduler is not None
    scheduler.deadlines["rare"] = 100
    candidate = next(item for item in scheduler.candidates if item.kind == "transformation")
    monkeypatch.setattr(scheduler, "choose_due", lambda *args, **kwargs: candidate)
    original_request = controller.multiform.request_transformation
    monkeypatch.setattr(controller.multiform, "request_transformation", lambda *args, **kwargs: None)

    controller._autonomous_timeout()
    assert scheduler.deadlines["rare"] == 100

    monkeypatch.setattr(controller.multiform, "request_transformation", original_request)
    controller._autonomous_timeout()
    assert scheduler.deadlines["rare"] == 600
    assert scheduler.cooldown_deadlines["magic"] == 1_100
    controller.shutdown()


def test_due_form_and_autonomous_action_do_not_consume_a_real_click(qapp, qtbot, tmp_path, monkeypatch):
    app, *_ = _multiform_controller(qapp, tmp_path)
    try:
        pet = app.primary_instance
        app._now_ms = lambda: 500
        pet.form_autoplay.deadlines["rare"] = 500
        calls = []
        monkeypatch.setattr(pet, "trigger_action", lambda *args, **kwargs: calls.append(kwargs))
        point = pet.window._scaled_body_rect.center().toPoint()
        qtbot.mousePress(pet.window, Qt.MouseButton.LeftButton, pos=point)
        assert pet.window.body_click_pending and not pet._try_due_form_switch(500)
        pet._autonomous_timeout()
        assert pet.autonomous_timer.interval() >= 25
        qtbot.mouseRelease(pet.window, Qt.MouseButton.LeftButton, pos=point)
        pet._schedule_autonomous()
        assert pet.autonomous_timer.interval() >= 25
        pet._autonomous_timeout()
        assert pet.form_autoplay.deadlines["rare"] == 500
        assert not calls and not pet.multiform.busy
        pet.window._single_click_timer.stop()
        pet.window._confirm_single_click()
        assert calls == [{"from_single_click": True}]
        pet._schedule_autonomous()
        assert pet.autonomous_timer.interval() == 1
        pet._autonomous_timeout()
        assert pet.multiform.busy and pet.form_autoplay.deadlines["rare"] == 1_000
    finally:
        app.shutdown()


@pytest.mark.parametrize(
    ("switch_mode", "phase", "release_early"),
    [
        ("instant", "resident", False),
        ("instant", "resident", True),
        ("transition", "resident", False),
        ("transition", "resident", True),
        ("transition", "exit", False),
    ],
)
def test_songyu_scripted_form_boundary_waits_for_confirmed_body_click(
    qapp, qtbot, switch_mode, phase, release_early,
):
    app, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="songyu", sound_enabled=False, voice_enabled=False,
            voice_subtitles_enabled=False, gaze_enabled=False, wander_enabled=False,
            autonomous_actions_enabled=False, form_switch_mode=switch_mode,
        ),
    )
    clock = [0]
    app._now_ms = lambda: clock[0]
    try:
        app.start(startup=True)
        pet = app.primary_instance
        assert pet.trigger_transformation("enterBell", manual=False)
        qtbot.waitUntil(lambda: pet.timeline.action == "summonBell")
        clock[0] = 10_000
        pet._animation_tick()
        qtbot.waitUntil(lambda: pet.timeline.action == "bellWave")
        assert pet.stable_form_id == "bell"
        pet.multiform.set_tuning({"default": 100}, {}, clock[0])
        if phase == "exit":
            clock[0] = 60_000
            pet._animation_tick()
            qtbot.waitUntil(lambda: pet.timeline.action == "dismissBell")

        window = pet.window
        point = window._scaled_body_rect.center().toPoint()
        assert window.body_hit_test(point)
        qtbot.mousePress(window, Qt.MouseButton.LeftButton, pos=point)
        if release_early:
            qtbot.mouseRelease(window, Qt.MouseButton.LeftButton, pos=point)
        assert window.body_click_pending
        started = pet._timeline_serial
        resident_deadline = pet.multiform._resident_deadline_ms
        clock[0] += 60_000
        pet._animation_tick()

        assert pet.stable_form_id == "bell"
        assert pet._timeline_serial == started
        assert pet.multiform.exit_requested == (phase == "exit")
        assert pet.multiform._resident_deadline_ms == resident_deadline
        if not release_early:
            qtbot.mouseRelease(window, Qt.MouseButton.LeftButton, pos=point)
        # Deliver the real timer's slot without running our simulated clock in real time.
        window._single_click_timer.stop()
        window._confirm_single_click()
        qtbot.waitUntil(lambda: pet._timeline_serial != started)
        assert pet._timeline_serial == started + 1
        assert pet.stable_form_id == "bell" and pet.timeline.action == "bellWave"
    finally:
        app.shutdown()


def test_progressive_residence_retries_original_maximum_after_body_capture_clears(qapp, qtbot):
    app, *_ = _controller(
        qapp,
        settings=AppSettings(
            sound_enabled=False, voice_enabled=False, gaze_enabled=False,
            wander_enabled=False, autonomous_actions_enabled=False,
        ),
        catalog_factory=lambda: _progressive_catalog(
            min_duration_ms=400, ramp_duration_ms=400, max_duration_ms=1_100,
            exit_chance_after_min=0, exit_chance_after_ramp=0,
        ),
    )
    clock = [0]
    app._now_ms = lambda: clock[0]
    try:
        app.start(startup=True)
        pet = app.primary_instance
        assert pet.trigger_transformation("moonlitRooftop", manual=False)
        qtbot.waitUntil(lambda: pet.timeline.action == "rooftopEnter")
        for clock[0] in (300, 600, 900):
            pet._animation_tick()
            qtbot.waitUntil(lambda: pet.timeline.started_ms == clock[0])
            assert pet.multiform.playing_resident

        window = pet.window
        point = QPoint(5, 5)  # The fixture atlas paints one opaque pixel per frame.
        qtbot.mousePress(window, Qt.MouseButton.LeftButton, pos=point)
        assert window.body_press_active
        started = pet._timeline_serial
        # The clip ends at 1,200. The next 300 ms resident clip would cross
        # the 1,100 ms residence maximum measured from the entry at 300.
        clock[0] = 1_200
        pet._animation_tick()
        assert pet.multiform.playing_resident and pet._timeline_serial == started
        assert pet.multiform._resident_started_ms == 300
        # Cancel the gesture before the hard maximum, then retry that same
        # boundary and exit without starting a new resident clip or deadline.
        qtbot.mouseRelease(window, Qt.MouseButton.LeftButton, pos=point)
        assert window.body_click_pending
        window.cancel_pending_click()
        pet._animation_tick()
        qtbot.waitUntil(lambda: pet.timeline.action == "rooftopExit")
        clock[0] += 300
        pet._animation_tick()
        assert pet.stable_form_id == "default" and not pet.multiform.busy
    finally:
        app.shutdown()


def test_song_end_rechecks_the_track_after_the_click_window(qapp, qtbot, tmp_path, monkeypatch):
    app, *_ = _multiform_controller(qapp, tmp_path)
    try:
        app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
        app.dispatch_menu(MenuCommand("form", "whiteFox"))
        pet = app.primary_instance
        owner = MusicOwner("form", pet.instance_id, pet.generation, pet.stable_form_id, 3)
        assert owner.form_id == "whiteFox"
        finished = Mock(return_value=True)
        restore = Mock()
        monkeypatch.setattr(app.music, "is_finished_track", finished)
        monkeypatch.setattr(pet, "_on_form_track_finished", restore)
        point = pet.window._scaled_body_rect.center().toPoint()
        qtbot.mousePress(pet.window, Qt.MouseButton.LeftButton, pos=point)
        timer = Mock()
        monkeypatch.setattr("shiyi_desktop_pet.app.QTimer", timer)
        app._form_track_finished(owner, 3)
        delay, context, retry = timer.singleShot.call_args.args
        assert delay >= 25 and context is pet
        qtbot.mouseRelease(pet.window, Qt.MouseButton.LeftButton, pos=point)
        retry()
        assert timer.singleShot.call_count == 2
        assert pet.window.body_click_pending
        pet.window.cancel_pending_click()
        finished.return_value = False
        timer.singleShot.call_args.args[2]()
        restore.assert_not_called()
        finished.return_value = True
        app._form_track_finished(owner, 3)
        restore.assert_called_once_with()
    finally:
        app.shutdown()


def test_ordinary_autonomous_deadline_waits_for_body_press(qapp, qtbot, monkeypatch):
    app, *_ = _controller(qapp, settings=AppSettings(gaze_enabled=False, wander_enabled=False))
    try:
        app.start(startup=True)
        pet = app.primary_instance
        pet._playback.autonomous_not_before_ms = 0
        trigger = Mock()
        monkeypatch.setattr(pet, "trigger_action", trigger)
        point = pet.window._scaled_body_rect.center().toPoint()
        qtbot.mousePress(pet.window, Qt.MouseButton.LeftButton, pos=point)
        pet._autonomous_timeout()
        qtbot.mouseRelease(pet.window, Qt.MouseButton.LeftButton, pos=point)
        pet._autonomous_timeout()
        assert pet.autonomous_timer.interval() >= 25
        trigger.assert_not_called()
        pet.window.cancel_pending_click()
        pet._autonomous_timeout()
        trigger.assert_called_once_with(ActionId.RANDOM, manual=False)
    finally:
        app.shutdown()


def test_random_interaction_fallback_uses_current_form_pool(qapp, tmp_path):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    controller.multiform._current_form = "whiteFox"
    try:
        assert controller._choose_random_action() == "foxResident"
    finally:
        controller.shutdown()


def test_legacy_sequence_is_not_scheduled_or_counted_as_autoplay(
    qapp, tmp_path, monkeypatch
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    controller._now_ms = lambda: 100
    scheduler = controller.form_autoplay
    calls = []
    original_record_started = scheduler.record_started

    def record_started(candidate, now_ms, *, automatic=False):
        calls.append((candidate.kind, candidate.key, automatic))
        original_record_started(candidate, now_ms, automatic=automatic)

    monkeypatch.setattr(scheduler, "record_started", record_started)
    try:
        scheduler.deadlines["rare"] = 500

        assert controller.catalog.sequences
        assert all(candidate.kind == "transformation" for candidate in scheduler.candidates)
        assert not controller.trigger_sequence("ritual", manual=False)
        assert controller.trigger_sequence("ritual", manual=True)

        assert calls == []
        assert scheduler.deadlines["rare"] == 500
        assert scheduler.cooldown_deadlines["magic"] == 0
    finally:
        controller.shutdown()


def test_non_default_switch_records_pending_manual_only_when_enter_starts(
    qapp, tmp_path, monkeypatch
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    scheduler = controller.form_autoplay
    calls = []
    original_record_started = scheduler.record_started

    def record_started(candidate, now_ms, *, automatic=False):
        calls.append((candidate.kind, candidate.key, automatic))
        original_record_started(candidate, now_ms, automatic=automatic)

    monkeypatch.setattr(scheduler, "record_started", record_started)
    try:
        controller.trigger_sequence("leaveAsFox")
        now[0] = 100
        controller._advance_manual(now[0])
        assert controller._current_form() == "whiteFox"

        assert controller.trigger_transformation("fullHumanChange")
        assert calls == []

        now[0] = 300
        controller._advance_manual(now[0])
        assert calls == [("transformation", "fullHumanChange", False)]
    finally:
        controller.shutdown()


def test_busy_manual_overwrite_records_only_last_pending_candidate(
    qapp, tmp_path, monkeypatch
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    scheduler = controller.form_autoplay
    calls = []
    original_record_started = scheduler.record_started

    def record_started(candidate, now_ms, *, automatic=False):
        calls.append((candidate.kind, candidate.key, automatic))
        original_record_started(candidate, now_ms, automatic=automatic)

    monkeypatch.setattr(scheduler, "record_started", record_started)
    try:
        controller.trigger_transformation("whiteFoxChange")
        calls.clear()
        now[0] = 200
        controller._advance_manual(now[0])

        assert not controller.trigger_transformation("fullHumanChange")
        assert not controller.trigger_sequence("ritual")
        now[0] = 300
        controller._advance_manual(now[0])
        now[0] = 500
        controller._advance_manual(now[0])

        assert controller.multiform.playing_sequence
        assert calls == []
    finally:
        controller.shutdown()


def test_autonomous_timer_uses_earlier_bucket_and_retains_due_while_busy(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    controller._now_ms = lambda: 0
    scheduler = controller.form_autoplay
    try:
        controller._autonomous_not_before_ms = 2_000
        scheduler.deadlines["rare"] = 500
        controller._schedule_autonomous()
        assert controller.autonomous_timer.interval() == 500

        controller.trigger_sequence("ritual")
        scheduler.deadlines["rare"] = 0
        controller._schedule_autonomous()
        assert not controller.autonomous_timer.isActive()
        assert scheduler.deadlines["rare"] == 0

        controller._hard_cancel_runtime()
        controller._schedule_autonomous()
        assert controller.autonomous_timer.interval() == 1
        assert scheduler.deadlines["rare"] == 0
    finally:
        controller.shutdown()


def test_due_bucket_blocked_by_cooldown_defers_without_hot_polling(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    controller._now_ms = lambda: 100
    scheduler = controller.form_autoplay
    try:
        controller._autonomous_not_before_ms = 5_000
        scheduler.deadlines["rare"] = 100
        scheduler.cooldown_deadlines["magic"] = 1_000

        controller._autonomous_timeout()

        assert scheduler.deadlines["rare"] == 1_100
        assert controller.autonomous_timer.interval() == 1_000
    finally:
        controller.shutdown()

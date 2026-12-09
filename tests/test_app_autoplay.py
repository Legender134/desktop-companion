from dataclasses import replace

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.settings import AppSettings

from app_support import _controller, _grouped_catalog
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

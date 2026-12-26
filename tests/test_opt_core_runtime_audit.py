"""Wave 2B regression checks for clock, routing and lifecycle boundaries."""

from dataclasses import replace
import sys
from threading import get_ident
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock
from uuid import uuid4

import pytest
from PySide6.QtCore import QPoint, QRectF
from PySide6.QtWidgets import QWidget

from app_support import GuardSpy, _controller
from shiyi_desktop_pet import hit_zones, settings, storage_service
from shiyi_desktop_pet.animation_player import AnimationTimeline
from shiyi_desktop_pet.app import DesktopPetApplication, main
from shiyi_desktop_pet.behavior import BehaviorEngine, BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect, Size
from shiyi_desktop_pet.instance_pack_reload import ReloadPreparationStale, prepare_reload, rollback_reload
from shiyi_desktop_pet.instance_router import InstanceRouter
from shiyi_desktop_pet.keyboard_hook import (
    LowLevelKeyboardHook, WM_KEYDOWN, WM_KEYUP, _WindowsKeyboardBackend,
)
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionRole, AnimationSpec, PetActionDefinition
from shiyi_desktop_pet.playback_coordinator import PlaybackCoordinator, PlaybackOwner
from shiyi_desktop_pet.settings import AppSettings, PetOverrides
from shiyi_desktop_pet.single_instance import SingleInstanceGuard
from shiyi_desktop_pet.speech_bubble import SpeechBubbleWindow
from shiyi_desktop_pet.wander import WanderPlanner
from shiyi_desktop_pet.wander_motion import WanderMotion
from test_app_pet_switch import live_summon_app
from test_multi_pet_routing import _place_pet, _send_key, two_pets
from test_runtime_responsiveness import runtime
from test_settings_v11_and_multipet_lifecycle import desktop
from test_stage3a_playback import wide_playback


def _moving_pet(hz=160, role=ActionRole.MOVE):
    spec = AnimationSpec(row=0, frame_count=8, frame_ms=90, loops=1)
    definition = PetActionDefinition("run", "run", "Run", 1, spec=spec, role=role, direction=1)
    playback = PlaybackCoordinator(BehaviorEngine(wander_enabled=True), AnimationTimeline())
    playback.start("run", 0)
    motion = WanderMotion(WanderPlanner(random=None))
    motion.action, motion.phase, motion.direction = "run", "travel", 1
    motion.target, motion.area = Point(900, 300), Rect(0, 0, 1000, 600)
    app = SimpleNamespace(
        _motion=motion, _settings=AppSettings(), wander_target=motion.target, _shut_down=False,
        catalog=SimpleNamespace(spec=lambda _: spec, definition=lambda _: definition),
        window=SimpleNamespace(screen=lambda: SimpleNamespace(refreshRate=lambda: hz)),
        _pet_size=lambda: Size(200, 100), _pet_position=lambda: Point(799, 300),
        _move_window=Mock(), _show_action_frame=Mock(return_value=True),
    )
    return playback, app


@pytest.mark.parametrize("hz", [144, 160])
def test_continuous_travel_keeps_media_and_screen_deadlines(hz):
    playback, app = _moving_pet(hz)
    for cycle in (1, 2, 100):
        samples = []
        now = cycle * 720
        assert playback.next_frame_delay_ms(app, now, motion_samples=samples) == 90
        assert len(samples) == 1 and 1 <= samples[0] <= 9
        assert playback.next_frame_delay_ms(app, now + 89) == 1
    app._motion.phase = "land"
    assert playback.next_frame_delay_ms(app, 720) == 16


def test_growing_pose_completes_at_reachable_destination(monkeypatch):
    playback, app = _moving_pet()
    finish = Mock()
    monkeypatch.setattr(playback, "finish_wander", finish)
    playback.advance_wander(app, 800, 0.1)
    assert app._motion.target == Point(800, 300)
    app._move_window.assert_called_once_with(app._motion.target)
    finish.assert_called_once_with(app, 800, app._motion.target)


def test_burst_speed_changes_preserve_source_fraction_and_pose_deadlines():
    playback, app = _moving_pet(role=ActionRole.BURST_MOVE)
    app._settings = replace(app._settings, animation_speed="fast")
    elapsed = playback.adjusted_time(app, 460)
    assert elapsed == 613
    before = app._motion.burst_progress(app, elapsed, app.catalog.definition("run"))
    app._settings = replace(app._settings, animation_speed="slow")
    assert playback.adjusted_time(app, 460) == elapsed
    assert playback.adjusted_time(app, 467) == 619
    assert app._motion.burst_progress(app, 619, app.catalog.definition("run")) >= before
    samples = []
    delay = playback.next_frame_delay_ms(app, 467, motion_samples=samples)
    assert samples and playback.adjusted_time(app, 467 + delay) == 630
    assert playback.adjusted_time(app, 466 + delay) < 630
    playback.start("run", 500)
    assert playback.adjusted_time(app, 525) == 520


def test_speed_menu_rearms_every_live_clock(two_pets, monkeypatch):
    app, first, second, *_ = two_pets
    monkeypatch.setattr(app, "_now_ms", lambda: 250)
    for pet in (first, second):
        pet.playback.start(pet.catalog.idle_action, 100)
        pet._runtime_hold_until_ms = 350
        monkeypatch.setattr(pet, "_sync_animation_timer_pacing", Mock())
    app.dispatch_menu(MenuCommand("animation_speed", "slow"))
    for pet in (first, second):
        pet._sync_animation_timer_pacing.assert_called_once()
        assert pet._adjusted_animation_time(250) == 250
        assert pet._adjusted_animation_time(300) == 290
        assert pet._runtime_hold_until_ms == 375


def test_nested_tick_cannot_advance_a_cold_pose_under_preparation(runtime, monkeypatch):
    app, pet = runtime
    tick = Mock()
    monkeypatch.setattr(pet.playback, "tick", tick)
    frame = pet.window.current_frame

    def nested_tick(work):
        pet._animation_tick()
        tick.assert_not_called()
        return work()

    monkeypatch.setattr(app, "_startup_media", nested_tick)
    monkeypatch.setattr(pet.catalog, "cached_rendered_frame", lambda *args: None)
    monkeypatch.setattr(pet.catalog, "rendered_frame", lambda *args: frame)
    monkeypatch.setattr(pet.catalog, "streams_action", lambda _: False)
    monkeypatch.setattr(pet.catalog, "is_wide_action", lambda _: False)
    assert pet._show_action_frame(pet.timeline.action, 0, synchronous=True)
    assert pet.animation_timer.isActive()
    pet._animation_tick()
    tick.assert_called_once()


def test_hover_leave_and_disable_keep_only_paired_releases(two_pets):
    app, pet, _, backend, _ = two_pets
    point = _place_pet(pet.window, 60, 80)
    app._publish_input_snapshot(point)
    assert _send_key(backend, WM_KEYDOWN, 4) == 1
    app._window_input_changed(pet.instance_id)
    assert app._snapshot_timer.isActive()
    assert _send_key(backend, WM_KEYDOWN, 5) == backend.call_next_result
    app.dispatch_menu(MenuCommand("toggle", False, "hover_digits_enabled"))
    assert _send_key(backend, WM_KEYUP, 4) == 1
    assert _send_key(backend, WM_KEYUP, 5) == backend.call_next_result


def test_eight_polls_share_one_sample_and_eight_hit_checks(monkeypatch):
    app = object.__new__(DesktopPetApplication)
    app.instance_router = InstanceRouter()
    app._shut_down = False
    app.ui = SimpleNamespace(focus_blocks_digits=False)
    app._snapshot_timer = Mock()
    app._last_input_snapshot = app._poll_cursor = None
    app.hook = Mock()
    clock = [100]
    app._now_ms = lambda: clock[0]
    app._cursor_position = Mock(return_value=QPoint(100, 50))
    refresh = Mock()
    pets = tuple(SimpleNamespace(
        _presentation=SimpleNamespace(refresh_hover_snapshot=refresh),
        hover_snapshot=SimpleNamespace(hit_test=lambda: True),
        effective_digit_shortcuts=lambda: {1: "hello"}, digit_input_available=lambda: True,
        instance_id=str(i), generation=0, stable_form_id="default",
    ) for i in range(8))
    monkeypatch.setattr(app.instance_router, "visible_instances", lambda: pets)
    for round_number in (1, 2):
        for _ in pets:
            assert app._poll_input_cursor() == QPoint(100, 50)
        assert refresh.call_count == 8 * round_number
        assert app._cursor_position.call_count == round_number
        clock[0] += 50
    app.hook.set_input_snapshot.assert_called_once()


def test_disabled_hook_starts_only_once_on_first_enable(qapp, monkeypatch):
    app, *_ = _controller(qapp, settings=AppSettings(hover_digits_enabled=False))
    try:
        start = Mock(wraps=app.hook.start)
        monkeypatch.setattr(app.hook, "start", start)
        app.start()
        start.assert_not_called()
        for enabled in (True, False, True):
            app.dispatch_menu(MenuCommand("toggle", enabled, "hover_digits_enabled"))
        start.assert_called_once()
    finally:
        app.shutdown()


@pytest.mark.skipif(sys.platform != "win32", reason="native message pump")
def test_native_hook_event_terminates_even_without_post(qapp, monkeypatch):
    post = Mock(return_value=False)
    monkeypatch.setattr(_WindowsKeyboardBackend, "post_quit", post)
    hook = LowLevelKeyboardHook(lambda: False)
    try:
        hook.start()
        worker, backend = hook._thread, hook._backend
        hook.stop(timeout=2)
        assert not worker.is_alive() and hook._callback is None
        assert backend._events[0] is None
        post.assert_not_called()
    finally:
        hook.stop()


def test_close_keeps_incomplete_video_reachable_until_nonblocking_retry(desktop, monkeypatch):
    start, _, _ = desktop
    app = start(AppSettings())
    pet = app.spawn_pet("shiyi", instance_id="p_2")
    wait = Mock(side_effect=[False, True])
    monkeypatch.setattr(pet.window, "wait_for_video_workers", wait)
    clear = Mock(wraps=pet._audio_player.clear_cache)
    monkeypatch.setattr(pet._audio_player, "clear_cache", clear)
    assert app.close_instance(pet.instance_id)
    assert wait.call_args.kwargs["deadline"] <= monotonic() + 0.35
    assert pet in app._retiring_instances and "video workers" not in pet._close_done
    assert pet.instance_id not in app.instances and not pet.window.isVisible()
    app._poll_retirements()
    assert wait.call_args.kwargs["deadline"] <= monotonic()
    assert not app._retiring_instances and "video workers" in pet._close_done
    clear.assert_called_once()


def test_shutdown_retries_only_incomplete_worker(runtime, monkeypatch):
    app, pet = runtime
    wait = Mock(side_effect=[False, True])
    monkeypatch.setattr(pet.window, "wait_for_video_workers", wait)
    app.shutdown()
    assert not app._shutdown_complete and "video workers" not in pet._close_done
    app.shutdown()
    assert app._shutdown_complete and wait.call_count == 2


def test_interactive_preferences_never_drain_or_fsync_on_gui(desktop, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    gui, syncs = get_ident(), []
    original = settings.os.fsync

    def record(handle):
        syncs.append(get_ident())
        original(handle)

    with monkeypatch.context() as patch:
        patch.setattr(settings.os, "fsync", record)
        with monkeypatch.context() as ordinary:
            ordinary.setattr(app._settings_writer, "drain", Mock(side_effect=AssertionError("GUI drain")))
            for command in (
                MenuCommand("video_decode_mode", "webp_only"), MenuCommand("ui_theme", "dark"),
                MenuCommand("form_switch_mode", "instant"), MenuCommand("effects_quality", "simplified"),
                MenuCommand("wallpaper_restore_on_exit", False),
                *(MenuCommand("toggle", True, key) for key in
                  ("sound_enabled", "menu_details_enabled", "auto_form_switch_enabled", "voice_enabled")),
            ):
                app.dispatch_menu(command)
        app._settings_writer.drain()
    saved = store.load()
    assert syncs and gui not in syncs
    assert saved.ui_theme == "dark" and saved.effects_quality == "simplified"
    assert saved.form_switch_mode == "instant" and saved.video_decode_mode == "webp_only"
    assert saved.sound_enabled and saved.voice_enabled and saved.menu_details_enabled and saved.auto_form_switch_enabled


def test_shutdown_preserves_external_conflict_even_with_new_geometry(desktop, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    external = b"[settings]\nschema_version = 11\nui_theme = dark\n"
    with monkeypatch.context() as patch:
        patch.setattr(settings.os, "fsync", lambda _: store.path.write_bytes(external))
        app.dispatch_menu(MenuCommand("ui_theme", "light"))
        app._settings_writer.drain()
    assert app._settings_conflict
    app.update_instance_settings("main", scale_percent=145)
    app._queue_settings()
    app.shutdown()
    assert store.path.read_bytes() == external


def test_clean_shutdown_does_not_rewrite_drained_settings(desktop):
    start, store, _ = desktop
    app = start(AppSettings())
    app.dispatch_menu(MenuCommand("ui_theme", "dark"))
    app.hide_all_instances()
    app._settings_writer.drain()
    before = store.save_generation
    app.shutdown()
    assert store.save_generation == before


@pytest.mark.parametrize("target_changed", [False, True])
def test_pet_switch_revalidates_only_target_inputs(live_summon_app, monkeypatch, target_changed):
    app = live_summon_app
    main_pet = app.primary_instance
    sibling = app.spawn_pet("openingPet", instance_id="p_a2")
    prepare = app._prepare_directory_media

    def prepare_with_change(*args, **kwargs):
        result = prepare(*args, **kwargs)
        if target_changed:
            app.update_instance_settings(main_pet.instance_id, scale_percent=150)
        else:
            app.update_instance_settings(sibling.instance_id, form_id="newForm")
        return result

    monkeypatch.setattr(app, "_prepare_directory_media", prepare_with_change)
    main_pet._switch_pet("summonedPet")
    if target_changed:
        assert main_pet.pet_id == "openingPet" and main_pet.scale_percent == 150
    else:
        assert main_pet.pet_id == app.settings.pet_id == "summonedPet"
        assert app.settings_store.saved[-1].instances["p_a2"].form_id == "newForm"


def test_reload_merges_unrelated_record_after_validation(live_summon_app):
    app = live_summon_app
    other = app.spawn_pet("summonedPet", instance_id="p_a2")
    plan = prepare_reload(
        app._pet_snapshot, (app.primary_instance.instance_id,), host=app,
        validate=lambda _: app.update_instance_settings(other.instance_id, form_id="newForm"),
    )
    try:
        assert plan.settings.instances[other.instance_id].form_id == "newForm"
    finally:
        rollback_reload(plan)


def test_install_retries_are_bounded_and_rollback_once(runtime, monkeypatch, tmp_path):
    app, _ = runtime
    transaction = SimpleNamespace(directory=tmp_path)
    refresh = Mock(side_effect=ReloadPreparationStale("churn"))
    rollback = Mock()
    monkeypatch.setattr(app, "_refresh_pets", refresh)
    monkeypatch.setattr(app, "_rollback_pack_install", rollback)
    with pytest.raises(ReloadPreparationStale):
        app._activate_pack_transaction("shiyi", transaction)
    assert refresh.call_count == 3
    rollback.assert_called_once_with(transaction, tmp_path.resolve())


@pytest.mark.parametrize("video", [False, True])
def test_current_form_does_not_discard_opening(wide_playback, monkeypatch, video):
    pet, _ = wide_playback
    request = Mock()
    monkeypatch.setattr(pet._preloader, "request_opening_strip_batches", request)
    pet.trigger_action("spellA")
    pending = pet._pending_transaction
    assert pending.grouped
    if video:
        pending = pet._pending_transaction = replace(pending, grouped=False, video_opening=True)
    token = pet._playback_token
    pet._request_form(pet._current_form())
    assert pet._pending_transaction is pending and pet._playback_token == token


def test_video_watchdog_rejects_old_claim_and_uses_ready_webp(wide_playback, monkeypatch):
    pet, _ = wide_playback
    monkeypatch.setattr(pet.catalog, "has_video", True)
    monkeypatch.setattr(pet.window, "prepare_video_opening", lambda *args: (True, None))
    monkeypatch.setattr(pet.window, "is_video_opening_in_flight", lambda *args: True)
    cancel = Mock()
    monkeypatch.setattr(pet.window, "cancel_video_opening", cancel)
    pet.trigger_action("spellB")
    old = pet._pending_transaction
    assert old.video_opening
    pet.trigger_action("spellA")
    pending = pet._pending_transaction
    assert pending.video_opening
    cancel.reset_mock()
    pet._expire_video_opening(old)
    assert pet._pending_transaction is pending and not cancel.called
    first = next(iter(pet.catalog.decode_strip_batch("spellA", "spellA", 0, 100, 1.0, use_canonical_mirror=True)))
    pet._preloader.surface_cache.put(first[0], 100, 1.0, first[2], frame=first[1])
    pet._expire_video_opening(pending)
    cancel.assert_called_once()
    assert pet._pending_transaction is None and pet.animation_timer.isActive()
    assert pet.timeline.action == "spellA" and pet.window.current_frame.identity[1:4:2] == ("spellA", 0)


def test_active_gpu_pose_updates_dpr_without_webp_pause(wide_playback, monkeypatch):
    pet, _ = wide_playback
    frame = pet.window.current_frame
    monkeypatch.setattr(type(pet.window), "video_hw_active", property(lambda _: True))
    monkeypatch.setattr(type(pet.window), "video_pending", property(lambda _: False))
    monkeypatch.setattr(pet.window, "video_pose", Mock(return_value=frame))
    update = Mock()
    monkeypatch.setattr(pet, "_show_frame", update)
    pet.animation_timer.start(100)
    pet._on_device_pixel_ratio_changed()
    update.assert_called_once_with(frame, lookahead=False)
    assert pet.animation_timer.isActive() and pet._dpr_refresh is None


def test_drag_owns_cold_cleanup_and_immediate_release(runtime, monkeypatch):
    _, pet = runtime
    target = QPoint(60, 40)
    monkeypatch.setattr(pet.catalog, "cached_rendered_frame", lambda *args: None)
    monkeypatch.setattr(pet, "_prepare_live_pose", Mock(side_effect=AssertionError("cold wait")))
    place = Mock()
    monkeypatch.setattr(pet, "_place_drag_target", place)

    def cleanup():
        assert pet.behavior.mode is BehaviorMode.DRAGGING
        pet._show_cleanup_frame()
        pet._finish_drag(target)

    with monkeypatch.context() as patch:
        patch.setattr(pet, "_hard_cancel_runtime", cleanup)
        pet._begin_drag()
    place.assert_called_once_with(target)
    assert pet.behavior.mode is not BehaviorMode.DRAGGING


def test_gaze_expiry_rearms_idle_deadline_immediately(runtime, monkeypatch):
    app, pet = runtime
    app._settings = replace(app._settings, gaze_enabled=True, gaze_mode="active")
    playback = pet.playback
    playback.live_gaze_active = playback._gaze_settled = True
    playback.last_cursor_move_ms = 0
    pet.behavior.request_gaze(0)
    monkeypatch.setattr(pet, "_now_ms", lambda: 8000)
    playback.gaze_tick(pet, playback.last_cursor_position, Mock())
    assert pet.behavior.mode is BehaviorMode.IDLE and pet.timeline.started_ms == 8000
    assert pet._animation_deadline == 8000 + pet.catalog.spec(pet.timeline.action).ms_until_next_frame(0)
    assert pet.animation_timer.isActive()


def test_no_work_for_ineligible_autonomy_and_cached_tuning(runtime, monkeypatch):
    app, pet = runtime
    app._settings = replace(app._settings, autonomous_actions_enabled=True, gaze_enabled=False)
    playback = pet.playback
    build = Mock(wraps=pet.catalog.interaction_actions_for)
    monkeypatch.setattr(pet.catalog, "interaction_actions_for", build)
    pet.behavior.begin_drag()
    assert not playback.autonomous_eligible(pet)
    build.assert_not_called()
    pet.behavior.end_drag()
    assert playback.autonomous_eligible(pet)
    original = playback._interaction_weights(pet, manual=False)
    assert original and playback._interaction_weights(pet, manual=False) is original
    assert build.call_count == 1
    action = original[0][0]
    app._settings = replace(app._settings, pet_overrides={pet.pet_id: PetOverrides(action_weights={action: 0})})
    assert action not in dict(playback._interaction_weights(pet, manual=False))
    assert build.call_count == 2


def test_exact_zone_edges_and_rejected_bounds_never_rebuild_vertices(monkeypatch):
    zones = hit_zones.parse_hit_zones([
        {"id": f"triangle{i}", "polygon": [[0.1, 0.1], [0.9, 0.1], [0.1, 0.9]],
         "priority": i, "actions": [{"action": "wave", "weight": 1}]} for i in range(32)
    ], "zones")
    resolver = hit_zones.HitZoneResolver(groups=(zones,))
    point = Mock(wraps=hit_zones._exact_point)
    monkeypatch.setattr(hit_zones, "_exact_point", point)
    hit = hit_zones.BodyHit("main", 0, "default", 0.99, 0.99, (0, 0))
    assert resolver.resolve(hit, zones).zone is None
    point.assert_not_called()
    assert resolver.resolve(replace(hit, nx=0.6, ny=0.4000000000000001), zones).zone is None
    assert point.call_count == 1
    assert resolver.resolve(replace(hit, nx=0.6, ny=0.4), zones).zone is zones[-1]
    assert point.call_count == 2


def test_hidden_stream_materializes_only_latest_text_once(qtbot, monkeypatch):
    class Anchor(QWidget):
        def visible_body_global_rect(self):
            return QRectF(100, 200, 80, 100)

    pet = Anchor()
    qtbot.addWidget(pet)
    bubble = SpeechBubbleWindow(pet)
    bubble.begin_stream()
    set_text = Mock(wraps=bubble._document.setPlainText)
    monkeypatch.setattr(bubble._document, "setPlainText", set_text)
    for i in range(100):
        bubble.update_stream(str(i))
    set_text.assert_not_called()
    pet.show()
    qtbot.waitUntil(bubble.isVisible)
    set_text.assert_called_once_with("99")
    pet.hide()
    bubble.update_stream("hidden")
    bubble.end_stream("complete")
    assert set_text.call_count == 1
    pet.show()
    qtbot.waitUntil(bubble.isVisible)
    assert set_text.call_count == 2 and bubble.accessibleName() == "complete"


def test_failed_ipc_releases_duplicate_before_retry_and_reports_exhaustion(qapp, monkeypatch):
    duplicate = SimpleNamespace(already_exists=True, close=Mock())
    owner = SimpleNamespace(already_exists=False, close=Mock())

    def mutex(_):
        return owner if duplicate.close.called else duplicate

    guard = SingleInstanceGuard(f"DesktopCompanion.Test.{uuid4().hex}", mutex_factory=mutex)
    monkeypatch.setattr(guard, "_send", Mock(return_value=False))
    try:
        assert guard.acquire() and guard.is_owner
        duplicate.close.assert_called_once()
    finally:
        guard.close()
    owner.close.assert_called_once()
    failed = GuardSpy(acquired=False)
    failed.last_delivery_succeeded = False
    assert main([], qapp=qapp, guard_factory=lambda: failed, run_event_loop=False) == 2


def test_migration_prompt_and_preflight_share_background_measurement(desktop, monkeypatch, tmp_path):
    start, _, root = desktop
    app = start(AppSettings())
    gui, workers = get_ident(), []

    def measure(path):
        assert path == root
        workers.append(get_ident())
        return storage_service.StorageUsage(total_bytes=12345, pack_count=1)

    monkeypatch.setattr(storage_service, "measure_storage_usage", measure)
    app._invalidate_storage_usage()
    assert app.storage_usage().total_bytes == 12345
    validate = Mock(return_value=tmp_path / "target")
    monkeypatch.setattr("shiyi_desktop_pet.app.validate_target_storage_dir", validate)
    monkeypatch.setattr(app.storage_migration, "start_switch", Mock(return_value=True))
    assert app.switch_pack_storage(tmp_path / "target", migrate_existing=True)
    assert validate.call_args.kwargs["required_bytes"] == 12345
    assert len(workers) == 1 and gui not in workers

"""Coverage for raster presentation, interaction coalescing and subtitle startup."""

from concurrent.futures import Future
import ctypes
from dataclasses import replace
import sys
from threading import get_ident
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QGuiApplication, QImage

from app_support import _controller
from shiyi_desktop_pet import app as app_module
from shiyi_desktop_pet import pet_window
from shiyi_desktop_pet import voice_controller
from shiyi_desktop_pet._dcomp_presenter import DCompPresenter
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_window import LayeredTransitionBuffer, PetWindow
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.speech_bubble import SpeechBubbleWindow
from shiyi_desktop_pet.voice_controller import VoiceController
from shiyi_desktop_pet.voice_pack import load_voice_pack
from shiyi_desktop_pet.voice_player import VoicePlayer
from test_dcomp_presenter import _asymmetric_frame
from test_pet_window import _body_frame, _wide_effect_frame
from test_voice_system import _Bubble, _clip, _write_voice, voice_assets


@pytest.mark.parametrize("enabled,thresholds,count,expected", [
    (True, (700, 10, 10), 10, 1),
    (True, (700, 10, 12), 10, 0),
    (False, (700, 10, 10), 11, 0),
    (True, (0, 10, 10), 11, 0),
])
def test_only_due_collection_runs_before_pet_windows_show(qapp, monkeypatch, enabled, thresholds, count, expected):
    collector = Mock()
    collector.isenabled.return_value = enabled
    collector.get_threshold.return_value = thresholds
    collector.get_count.return_value = (1, 2, count)
    monkeypatch.setattr(app_module, "gc", collector)
    controller, *_ = _controller(qapp)
    try:
        assert collector.collect.call_count == expected
        if expected:
            collector.collect.assert_called_once_with(2)
        controller.start()
        assert collector.collect.call_count == expected
        collector.set_threshold.assert_not_called()
        collector.disable.assert_not_called()
    finally:
        controller.shutdown()


@pytest.mark.parametrize("mirrored", [False, True])
@pytest.mark.parametrize("surface_width", [3, 5])
def test_layered_buffer_draws_physical_pixels_without_detaching_source(mirrored, surface_width):
    pixels = (ctypes.c_uint32 * 12)(*[0xFFFFFFFF] * 12)
    target = LayeredTransitionBuffer()
    target.bits, target.width, target.height = ctypes.addressof(pixels), 6, 2
    source = QImage(4, 2, QImage.Format.Format_ARGB32_Premultiplied)
    source.fill(0)
    source.setPixel(0, 0, 0xFFFF0000)
    source.setPixel(2, 1, 0xFF00FF00)
    source.setDevicePixelRatio(1.75)
    key = source.cacheKey()
    assert target.paint(source, 4, 2, surface_width, mirrored)
    for y in range(2):
        for x in range(surface_width):
            expected = source.pixel(3 - x if mirrored else x, y) if x < 4 else 0
            assert pixels[y * 6 + x] == expected
        assert pixels[y * 6 + 5] == 0xFFFFFFFF
    assert source.cacheKey() == key and source.devicePixelRatio() == 1.75


@pytest.mark.skipif(sys.platform != "win32", reason="native DIB section")
def test_transition_buffer_reuses_capacity_and_releases_on_hide(qtbot):
    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    window.show()
    target = window._transition_buffer
    dc = pet_window._get_dc(None)
    try:
        assert target.ensure(dc, 640, 480)
        handles = target.dc, target.bitmap, target.bits
        assert target.ensure(dc, 128, 64)
        assert (target.dc, target.bitmap, target.bits) == handles
        window.hide()
        assert not (target.dc or target.bitmap or target.bits)
    finally:
        pet_window._release_dc(None, dc)
        target.release()


def test_only_real_raster_paint_satisfies_opening_and_skips_extra_flush(qtbot, monkeypatch):
    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    window.set_frame(_body_frame(), 100)
    window.show()
    qtbot.waitUntil(lambda: window.frame_presented)
    painted = Mock(wraps=window.repaint)
    monkeypatch.setattr(window, "repaint", painted)
    atomic = []
    monkeypatch.setattr(window, "_present_layered_geometry_atomic", lambda rect: atomic.append(window.frame_presented))
    confirmed = []
    with window.presentation_tick():
        window.set_frame(_wide_effect_frame(), 100)
        window.after_frame_presented(lambda: confirmed.append(window.surface_serial))
        window.flush_opening_pose()
    window.flush_opening_pose()
    assert atomic == [False] and confirmed == [window.surface_serial]
    painted.assert_called_once()


def test_prescaled_normal_geometry_is_reused_only_for_matching_pose(qtbot, monkeypatch):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog, use_window_mask=False)
    qtbot.addWidget(window)
    frame = _asymmetric_frame()
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: 1.0)
    actor = Mock(wraps=catalog.actor_rect)
    monkeypatch.setattr(catalog, "actor_rect", actor)
    window.set_frame(frame, 100, prescaled=frame.image)
    next_pose = replace(frame, identity=(*frame.identity[:3], 42))
    with window.presentation_tick():
        window.set_frame(next_pose, 100, prescaled=frame.image)
    assert actor.call_count == 1 and window.current_frame is next_pose
    changed = replace(next_pose, anchor=next_pose.anchor + QPoint(2, 0))
    window.set_frame(changed, 100, prescaled=frame.image)
    assert actor.call_count == 2
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: 1.75)
    window.set_frame(changed, 100, prescaled=frame.image)
    assert actor.call_count == 3


def test_dcomp_upload_uses_cached_rect_until_geometry_invalidated():
    presenter = object.__new__(DCompPresenter)
    presenter._closed = False
    presenter._visible = True
    presenter._last_rect = (10, 30, 200, 200)
    presenter._geometry_dirty = False
    presenter._visual_hwnd = 0
    presenter.sync_geometry = Mock(return_value=(200, 200))
    # Stop at the real driver's boundary, including its normal fallback.
    presenter._ensure_swapchain = Mock(side_effect=RuntimeError("simulated device failure"))
    presenter.close = Mock()
    assert not presenter.present(_asymmetric_frame().image)
    presenter.sync_geometry.assert_not_called()
    presenter.invalidate_geometry()
    assert not presenter.present(_asymmetric_frame().image)
    presenter.sync_geometry.assert_called_once_with(visible=True)


@pytest.fixture
def runtime(qapp):
    app, *_ = _controller(qapp, settings=AppSettings(
        gaze_enabled=False, autonomous_actions_enabled=False, sound_enabled=False,
        voice_enabled=False, voice_subtitles_enabled=False, auto_update_check_enabled=False,
    ))
    try:
        app.start(startup=True)
        app.animation_timer.stop()
        yield app, app.primary_instance
    finally:
        app.shutdown()


def test_hover_samples_alpha_once_per_pose_and_skips_stationary_outside(runtime, monkeypatch):
    app, pet = runtime
    frame = _asymmetric_frame()
    pet.window.set_frame(frame, 100, prescaled=frame.image)
    origin = pet.window.body_global_rect().topLeft().toPoint()
    cursor = origin - QPoint(20, 20)
    hook = Mock()
    monkeypatch.setattr(app.hook, "set_input_snapshot", hook, raising=False)
    monkeypatch.setattr(app, "_cursor_position", lambda: cursor)
    app._publish_input_snapshot()
    hook.reset_mock()
    schedule = Mock(wraps=app._schedule_input_snapshot)
    monkeypatch.setattr(app, "_schedule_input_snapshot", schedule)
    for i in range(8):
        pet.window.set_frame(replace(frame, identity=(*frame.identity[:3], i)), 100, prescaled=frame.image)
        pet._refresh_hover_snapshot()
    schedule.assert_not_called()
    hook.assert_not_called()
    cursor = origin + QPoint(140, 67)
    app._publish_input_snapshot()
    assert not pet.hover_snapshot.cursor_hit
    mirrored = replace(frame, mirrored=True)
    pet.window.set_frame(mirrored, 100, prescaled=frame.image)
    sample = Mock(wraps=pet.window.body_hit_test)
    monkeypatch.setattr(pet.window, "body_hit_test", sample)
    pet._refresh_hover_snapshot()
    app._flush_input_snapshot()
    app._publish_input_snapshot()
    sample.assert_called_once()
    assert pet.hover_snapshot.cursor_hit
    hook.assert_called_once()


@pytest.mark.parametrize("cancel", [False, True])
def test_drag_shows_first_move_immediately_and_saves_only_final_position(runtime, monkeypatch, cancel):
    app, pet = runtime
    pet._begin_drag()
    baseline = app._settings
    save = Mock(wraps=pet._save_window_position)
    monkeypatch.setattr(pet, "_save_window_position", save)
    first = app.qapp.primaryScreen().availableGeometry().topLeft() + QPoint(10, 10)
    for i in range(20):
        pet._drag_to(first + QPoint(i, i))
    assert pet.window.pet_position().toPoint() == first
    assert app._settings is baseline
    save.assert_not_called()
    if cancel:
        pet.window.drag_cancelled.emit()
    else:
        pet.window.drag_finished.emit(first + QPoint(25, 25))
    delta = 19 if cancel else 25
    assert pet.window.pet_position().toPoint() == first + QPoint(delta, delta)
    save.assert_called_once()
    assert pet._drag_target is None and not pet._drag_timer.isActive()


def test_live_scale_coalesces_and_finishes_from_worker(runtime, monkeypatch, qtbot):
    app, pet = runtime
    threads = []
    preload = pet.catalog.preload_frame

    def record(*args, **kwargs):
        threads.append(get_ident())
        return preload(*args, **kwargs)

    monkeypatch.setattr(pet.catalog, "preload_frame", record)
    preview = Mock(wraps=pet.window._scale_preview_surface)
    monkeypatch.setattr(pet.window, "_scale_preview_surface", preview)
    pet.preview_scale(105)
    for n in range(106, 131):
        pet.preview_scale(n)
    assert preview.call_count == 1 and pet._queued_scale == 130
    app.dispatch_menu(MenuCommand("scale", 130))
    qtbot.waitUntil(lambda: not pet.window.scale_preview_active)
    assert threads and get_ident() not in threads
    assert pet.window.scale_percent == 130 and pet._queued_scale is None


def test_speculation_and_press_feedback_never_confirm_a_click_early(runtime, monkeypatch, qtbot):
    _, pet = runtime
    pos = pet.window._scaled_body_rect.center().toPoint()
    geometry = pet.window.geometry()
    trigger, warm, resolve, voice = Mock(), Mock(), Mock(), Mock()
    monkeypatch.setattr(pet, "trigger_action", trigger)
    monkeypatch.setattr(pet, "_warm_click_prefix", warm)
    monkeypatch.setattr(pet._hit_zone_resolver, "resolve", resolve)
    monkeypatch.setattr(pet.voice, "speak", voice)
    rng = pet._rng.getstate()
    qtbot.mousePress(pet.window, Qt.MouseButton.LeftButton, pos=pos)
    assert pet.window._press_feedback and pet.window.geometry() == geometry
    assert pet.window.body_hit_test(pos)
    warm.assert_not_called()
    qtbot.mouseRelease(pet.window, Qt.MouseButton.LeftButton, pos=pos)
    assert not pet.window._press_feedback
    assert pet.window._single_click_timer.interval() == QGuiApplication.styleHints().mouseDoubleClickInterval()
    assert pet.window.body_click_pending and rng == pet._rng.getstate()
    warm.assert_called_once()
    assert warm.call_args.args[0] in dict(pet._playback.random_candidates(pet, manual=True))
    resolve.assert_not_called()
    trigger.assert_not_called()
    voice.assert_not_called()
    qtbot.mouseDClick(pet.window, Qt.MouseButton.LeftButton, pos=pos)
    assert not pet.window.body_click_pending
    trigger.assert_called_once()
    resolve.assert_not_called()


def test_drag_preserves_closed_hand_cursor_until_release(runtime, qtbot):
    _, pet = runtime
    win = pet.window
    pos = win._scaled_body_rect.center().toPoint()
    qtbot.mousePress(win, Qt.MouseButton.LeftButton, pos=pos)
    assert win._press_feedback and win.cursor().shape() == Qt.CursorShape.ClosedHandCursor
    step = max(20, QGuiApplication.styleHints().startDragDistance() + 8)
    qtbot.mouseMove(win, pos + QPoint(step, 0))
    assert win._drag_active
    assert win._press_feedback and win.cursor().shape() == Qt.CursorShape.ClosedHandCursor
    qtbot.mouseRelease(win, Qt.MouseButton.LeftButton, pos=pos + QPoint(step, 0))
    assert not win._drag_active and not win._press_feedback
    assert win.cursor().shape() != Qt.CursorShape.ClosedHandCursor


def test_subtitle_prewarm_precedes_first_window_and_reanchors_only_on_body_change(qapp, qtbot, monkeypatch):
    warmed = Mock(wraps=app_module.prewarm_subtitle_font)
    monkeypatch.setattr(app_module, "prewarm_subtitle_font", warmed)
    app, *_ = _controller(qapp)
    try:
        warmed.assert_called_once()
        assert not app.window.isVisible()
        app.window.set_frame(_body_frame(), 100)
        app.window.show()
        bubble = SpeechBubbleWindow(app.window)
        bubble.show_text("桌面灵伴向你问好。")
        assert bubble._document.defaultFont().pointSizeF() == 11.0
        anchor = Mock(wraps=bubble._anchor_body_rect)
        monkeypatch.setattr(bubble, "_anchor_body_rect", anchor)
        for _ in range(3):
            app.window.repaint()
        anchor.assert_not_called()
        frame = _body_frame()
        app.window.set_frame(replace(frame, body_rect=QRect(0, 4, 192, 204)), 100)
        assert anchor.called
    finally:
        app.shutdown()


@pytest.mark.parametrize("subtitles", [False, True])
def test_startup_warms_selected_voice_glyphs_on_gui_at_placement_dpr(
    qapp, voice_assets, monkeypatch, subtitles,
):
    directory, pet = voice_assets
    _write_voice(directory, [_clip(text="雨后初晴，云开月明。"), _clip("second", text="今夜的月亮很圆！")])
    gui = get_ident()
    warmed = []
    original = app_module.prewarm_voice_subtitles

    def warm(pack, dpr):
        warmed.append((get_ident(), [clip.text for clip in pack.clips], dpr))
        original(pack, dpr)

    monkeypatch.setattr(app_module, "prewarm_voice_subtitles", warm)
    monkeypatch.setattr(app_module.DesktopPetApplication, "_placement_dpr", lambda self, placement: 1.75)
    controller, *_ = _controller(
        qapp, pet_registry=PetRegistry(directory.parent, None),
        settings=AppSettings(pet_id=pet.pet_id, voice_enabled=False, voice_subtitles_enabled=subtitles),
    )
    try:
        assert warmed == ([(gui, ["雨后初晴，云开月明。", "今夜的月亮很圆！"], 1.75)] if subtitles else [])
        assert controller.voice._bubble is None
        assert not controller.window.isVisible()
    finally:
        controller.shutdown()


@pytest.mark.parametrize(("allowed", "has_action"), [(False, True), (True, False), (True, True)])
def test_speech_envelope_requires_an_active_consumer_on_play_and_resume(
    voice_assets, qapp, monkeypatch, allowed, has_action,
):
    directory, pet = voice_assets
    _write_voice(directory, [_clip(**({"speakingAction": "talkGentle"} if has_action else {}))])
    request = Mock(side_effect=lambda _: Future())
    monkeypatch.setattr(voice_controller, "request_speech_envelope", request)
    player = Mock(spec=VoicePlayer)
    player.play.return_value = 7
    controller = VoiceController(player=player, bubble=_Bubble(), start_speaking=Mock(), now_ms=lambda: 10)
    try:
        assert controller.speak(load_voice_pack(directory, pet), form_id="default", allow_speaking_action=allowed)
        utterance = controller._utterance
        assert request.call_count == int(allowed and has_action)
        if utterance.envelope_job is not None:
            utterance.envelope_job.cancel()
        utterance.suspended = True
        controller.resume_pack_media(lambda _: False)
        assert request.call_count == 2 * int(allowed and has_action)
    finally:
        controller.close()


def test_click_preview_uses_a_copy_of_the_current_random_state(runtime, monkeypatch):
    from random import Random
    from shiyi_desktop_pet.hit_zones import BodyHit

    _, pet = runtime
    hit = BodyHit(pet.instance_id, pet.generation, pet.stable_form_id, 0.5, 0.5, (20, 30), zone_eligible=False)
    choices = [(name, i + 1) for i, name in enumerate(list(pet.catalog.action_ids)[:3])]
    assert len(choices) == 3
    monkeypatch.setattr(pet.playback, "random_candidates", lambda app, *, manual: choices)
    guessed = []
    monkeypatch.setattr(pet, "_warm_click_prefix", guessed.append)
    history = pet.playback.last_random_action, pet.playback.last_random_group
    for seed in range(48):
        pet._rng.seed(seed)
        state = pet._rng.getstate()
        pet._preview_body_click(hit)
        assert pet._rng.getstate() == state
        assert (pet.playback.last_random_action, pet.playback.last_random_group) == history
        # Match the inclusive interval used for the actual random action.
        ticket = Random(seed).randint(1, sum(w for _, w in choices))
        for name, weight in choices:
            ticket -= weight
            if ticket <= 0:
                assert guessed[-1] == name
                break
    assert len(guessed) == 48 and set(guessed) == {name for name, _ in choices}


def test_running_loop_ignores_duplicate_ready_events_without_hiding_errors(runtime, monkeypatch):
    from shiyi_desktop_pet._animation_atlas import AtlasFrameError

    _, pet = runtime
    generation = pet._preloader.generation
    tick, watch, pause = Mock(), Mock(), Mock()
    monkeypatch.setattr(pet._preloader, "watch_frame", watch)
    monkeypatch.setattr(pet, "_animation_tick", tick)
    monkeypatch.setattr(pet, "_pause_failed_playback", pause)
    pet._watch_stream_frame("cell", 100, 1.25, False, covered=True)
    target = pet._stream_request
    watch.assert_called_once_with("cell", 100, 1.25, cap_to_native=False)
    for _ in range(3):
        pet._on_stream_frame_ready(generation, target)
    tick.assert_not_called()
    failure = AtlasFrameError("idle", OSError("decode failed"))
    pet._on_stream_frame_failed(generation, target, failure)
    pause.assert_called_once_with(failure)
    # The same key in a new presentation no longer has a covering loop.
    pet._watch_stream_frame("cell", 100, 1.25, False)
    pet._on_stream_frame_ready(generation, target)
    tick.assert_called_once_with(surface_arrived=True)

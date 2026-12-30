from dataclasses import replace
from threading import Event, get_ident

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFocusEvent, QImage
from PySide6.QtWidgets import QApplication, QLabel, QWidget

from shiyi_desktop_pet.async_preloader import PreloadCancelled, scale_surface, window_mask_image
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.playback_coordinator import PlaybackOwner
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.ui.widgets import ScaleControl

from app_support import FakeHook, FakeTray, SpyPetWindow, _controller
from pack_support import dynamic_atlas, dynamic_manifest, write_manifest


@pytest.mark.parametrize(
    ("pet_id", "slot_actions"),
    (
        ("shiyi", tuple(action for action in ActionId if action is not ActionId.RANDOM)),
        ("nangongwan", ("idle", "moveRight", "moveLeft", "offerVeil", "offerVeil",
                       "offerVeil", "offerVeil", "observe", "offerVeil")),
        ("ziling", ("idle", "moveRight", "moveLeft", "salute", "veilTouch", "pipaCast", "bellAndOrbs", "dualOrbs", None)),
        ("songyu", ("idle", "moveRight", "moveLeft", "blowTea", "talismanProbe", "jadeScroll", "gentleSmile", None, None)),
    ),
)
def test_digit_and_random_action_mapping_uses_the_current_pack(qapp, pet_id, slot_actions):
    controller, _, _, hooks, _ = _controller(
        qapp, settings=AppSettings(pet_id=pet_id, sound_enabled=False)
    )
    try:
        details = next(
            item.description for item in controller.menu_controller.items
            if item.checked_from == "hover_digits_enabled"
        )
        raw_slots = {
            "ziling": ("idle", "moveRight", "moveLeft", *("salute",) * 6),
            "songyu": ("idle", "moveRight", "moveLeft", *("blowTea",) * 6),
        }.get(pet_id, slot_actions)
        assert tuple(controller.catalog.hotkey_action(n) for n in range(1, 10)) == raw_slots
        for digit, action in enumerate(slot_actions, start=1):
            previous = controller.current_action
            hooks[0].digit_pressed.emit(digit)
            if action is None:
                assert controller.current_action == previous
                assert f"{digit}=" not in details
            else:
                assert controller.current_action == action
                assert f"{digit}={controller.catalog.definition(action).label}" in details

        if pet_id in {"songyu", "ziling"}:
            # The expanded slots have just played every interaction for these pets.
            now = controller._now_ms()
            cooldown = max(controller.catalog.definition(action).cooldown_ms for action in controller.catalog.action_ids)
            controller._now_ms = lambda: now + cooldown + 1
        hooks[0].digit_pressed.emit(0)
        assert controller.current_action in controller.catalog.showcase_actions()
        assert "0=按权重随机" in details

        with pytest.raises(ValueError):
            controller._digit_pressed(10)
    finally:
        controller.shutdown()


def test_primary_runtime_shares_playback_flags_during_landing_and_form_resume(qapp, monkeypatch):
    controller, *_ = _controller(qapp)
    try:
        controller.start()
        pet = controller.primary_instance
        assert pet is not None
        for field in ("_in_playback_tick", "_visual_suspended"):
            assert getattr(controller, field) is False
            with monkeypatch.context() as patch:
                patch.setattr(pet, field, True)
                assert getattr(controller, field) is True
            assert getattr(controller, field) is False
    finally:
        controller.shutdown()


@pytest.mark.parametrize("locked", [False, True])
def test_guzheng_fixed_digits_and_double_click_stay_in_form_and_refresh_the_matrix(qapp, qtbot, locked):
    controller, _, _, hooks, _ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="songyu", sound_enabled=False, voice_enabled=False, voice_subtitles_enabled=False,
            gaze_enabled=False, wander_enabled=False, autonomous_actions_enabled=False,
            auto_form_switch_enabled=not locked, form_switch_mode="instant", auto_update_check_enabled=False,
        ),
    )
    try:
        controller.start()
        pet = controller.primary_instance
        pet.animation_timer.stop()
        hub = controller.ui.open_hub("behavior", instance_id=pet.instance_id)
        original = dict(pet.effective_digit_shortcut_labels())
        assert hub.page.findChild(QWidget, "keycap4").accessibleName() == f"4　{original[4]}"

        pet._request_form("guzheng")
        qtbot.waitUntil(lambda: hub.page.findChild(QWidget, "keycap2").accessibleName() == "2　未分配")
        assert pet.stable_form_id == "guzheng"
        assert pet.effective_digit_shortcuts() == {0: ActionId.RANDOM, 1: "guzhengIdle", 4: "guzhengPlay"}
        labels = dict(pet.effective_digit_shortcut_labels())
        assert labels[4] in hub.page.findChild(QLabel, "doubleClickActionHint").text()
        details = next(item.description for item in pet.menu_controller.items if item.checked_from == "hover_digits_enabled")
        for digit in range(10):
            assert hub.page.findChild(QWidget, f"keycap{digit}").accessibleName() == f"{digit}　{labels.get(digit, '未分配')}"
            assert (f"{digit}=" in details) == (digit in labels)

        controller.ui._set_focus(False)
        hooks[0].digit_pressed.emit(1)
        assert pet.current_action == "guzhengIdle"
        for digit in (2, 3, 5, 6, 7, 8, 9):
            hooks[0].digit_pressed.emit(digit)
            assert pet.current_action == "guzhengIdle"
            assert pet.stable_form_id == "guzheng"
        hooks[0].digit_pressed.emit(4)
        assert pet.current_action == "guzhengPlay"
        hooks[0].digit_pressed.emit(1)
        pet.window.action_requested.emit(ActionId.JUMP)
        assert (pet.stable_form_id, pet.current_action) == ("guzheng", "guzhengPlay")
    finally:
        controller.shutdown()


def test_user_action_named_random_does_not_override_the_random_shortcut(qapp, tmp_path):
    manifest = dynamic_manifest()
    manifest["actions"]["random"] = {
        **manifest["actions"]["manualShowcase"], "label": "A specific animation"
    }
    manifest["digitShortcuts"] = {"4": "random"}
    pack = write_manifest(tmp_path, manifest)
    assert dynamic_atlas().save(str(pack / "spritesheet.webp"), "WEBP")
    controller, _, _, hooks, _ = _controller(
        qapp,
        settings=AppSettings(pet_id=manifest["id"]),
        pet_registry=PetRegistry(tmp_path, None),
    )
    try:
        assert dict(controller.catalog.digit_shortcut_labels())[4] == "A specific animation"
        hooks[0].digit_pressed.emit(4)
        assert controller.current_action == "random"
        hooks[0].digit_pressed.emit(0)
        assert controller.current_action == "hello"
    finally:
        controller.shutdown()


def test_declared_shortcuts_can_play_independent_hidden_movement_and_burst(qapp, tmp_path, monkeypatch):
    manifest = dynamic_manifest()
    manifest["forms"]["default"].update(burstRightAction="dashRight", burstLeftAction="dashLeft")
    manifest["actions"]["quietWalk"] = {
        **manifest["actions"]["walkRight"], "showInMenu": False, "autoplayWeight": 0,
    }
    manifest["actions"]["quietBurst"] = {
        **manifest["actions"]["dashRight"], "showInMenu": False, "autoplayWeight": 0,
    }
    manifest["digitShortcuts"] = {"4": "quietWalk", "5": "quietBurst"}
    pack = write_manifest(tmp_path, manifest)
    assert dynamic_atlas().save(str(pack / "spritesheet.webp"), "WEBP")
    controller, _, _, hooks, _ = _controller(
        qapp, settings=AppSettings(pet_id=manifest["id"]), pet_registry=PetRegistry(tmp_path, None),
    )
    try:
        pet = controller.primary_instance
        calls = []
        monkeypatch.setattr(pet._playback, "play_action", lambda _instance, action, **_options: calls.append(action))
        assert pet.effective_digit_shortcuts()[2] == "walkRight"
        hooks[0].digit_pressed.emit(4)
        hooks[0].digit_pressed.emit(5)
        assert calls == ["quietWalk", "quietBurst"]
    finally:
        controller.shutdown()


def test_explicit_shortcut_plays_current_forms_hidden_extra_move(qapp, qtbot, tmp_path):
    manifest = dynamic_manifest()
    manifest["forms"]["default"]["extraMoveRightActions"] = ["quietWalk"]
    manifest["actions"]["quietWalk"] = {
        **manifest["actions"]["walkRight"], "label": "轻行",
        "showInMenu": False, "autoplayWeight": 0,
    }
    manifest["digitShortcuts"] = {"4": "quietWalk"}
    pack = write_manifest(tmp_path, manifest)
    assert dynamic_atlas().save(str(pack / "spritesheet.webp"), "WEBP")
    controller, _, _, hooks, _ = _controller(
        qapp,
        settings=AppSettings(
            pet_id=manifest["id"], gaze_enabled=False, wander_enabled=False,
            sound_enabled=False, auto_update_check_enabled=False,
        ),
        pet_registry=PetRegistry(tmp_path, None),
    )
    try:
        controller.start()
        pet = controller.primary_instance
        assert pet.catalog.forms_for_action("quietWalk") == ("default",)
        assert pet.effective_digit_shortcuts()[2] == "walkRight"
        assert pet.effective_digit_shortcuts().get(4) == "quietWalk"
        assert pet.timeline.action == "rest"

        hooks[0].digit_pressed.emit(4)
        qtbot.waitUntil(lambda: pet.timeline.action == "quietWalk")
        assert pet.current_action == "quietWalk"
        assert pet.window.current_frame.identity[1] == "quietWalk"
        assert pet.stable_form_id == "default"
    finally:
        controller.shutdown()


def test_qa_window_is_enumerable_without_changing_default_window_type(qapp):
    qa_controller, *_ = _controller(qapp, qa_window=True)
    default_controller, *_ = _controller(qapp)
    try:
        assert (
            qa_controller.window.windowFlags() & Qt.WindowType.WindowType_Mask
        ) == Qt.WindowType.Window
        assert qa_controller.window.windowTitle() == "DesktopCompanion QA"
        assert (
            default_controller.window.windowFlags() & Qt.WindowType.WindowType_Mask
        ) == Qt.WindowType.Tool
        assert default_controller.window.windowTitle() != "DesktopCompanion QA"
    finally:
        qa_controller.shutdown()
        default_controller.shutdown()


def test_hook_start_failure_keeps_pet_running_and_disables_session_shortcut(qapp):
    hooks = []
    trays = []

    def hook_factory(hit_test, *, enabled=True):
        hook = FakeHook(
            hit_test, enabled=enabled, start_error=RuntimeError("installation failed")
        )
        hooks.append(hook)
        return hook

    def tray_factory(window, menu):
        tray = FakeTray(window, menu)
        trays.append(tray)
        return tray

    controller, store, _, _, _ = _controller(
        qapp, hook_factory=hook_factory, tray_factory=tray_factory
    )
    controller.start(startup=False)

    assert controller.window.isVisible()
    assert controller.settings.hover_digits_enabled is False
    assert hooks[0].enabled is False
    assert len(trays[0].messages) == 1
    controller.shutdown()
    assert hooks[0].stopped
    assert trays[0].hidden
    assert store.saved[-1].hover_digits_enabled is True


def test_startup_show_suppresses_activation_but_later_activation_is_explicit(qapp):
    startup, _, _, _, _ = _controller(qapp, window_factory=SpyPetWindow)
    try:
        startup.start(startup=True)

        assert startup.window.show_without_activation == [True]
        assert not startup.window.testAttribute(
            Qt.WidgetAttribute.WA_ShowWithoutActivating
        )
        assert startup.window.raise_calls == 0

        startup.activate()
        assert startup.window.show_without_activation[-1] is False
        assert startup.window.raise_calls == 1
        assert startup.window.activate_calls == 1
    finally:
        startup.shutdown()

    normal, _, _, _, _ = _controller(qapp, window_factory=SpyPetWindow)
    try:
        normal.start(startup=False)
        assert normal.window.show_without_activation == [False]
        assert normal.window.raise_calls == 1
    finally:
        normal.shutdown()


def test_runtime_hook_failure_uses_last_error_and_notifies_only_once(qapp):
    controller, _, _, hooks, trays = _controller(qapp)
    controller.start(startup=True)
    hooks[0].last_error = RuntimeError("sanitized runtime failure")
    hooks[0].hook_failed.emit("keyboard hook failed")
    hooks[0].hook_failed.emit("keyboard hook failed again")

    assert controller.settings.hover_digits_enabled is False
    assert len(trays[0].messages) == 1
    controller.shutdown()


def test_menu_dispatch_updates_runtime_settings_and_shutdown_saves(qapp):
    controller, store, startup, hooks, _ = _controller(qapp)
    controller.start(startup=True)
    controller.dispatch_menu(MenuCommand("toggle", True, "wander_enabled"))
    controller.dispatch_menu(MenuCommand("toggle", False, "gaze_enabled"))
    controller.dispatch_menu(MenuCommand("toggle", True, "menu_details_enabled"))
    controller.dispatch_menu(MenuCommand("toggle", True, "startup_enabled"))
    controller.dispatch_menu(MenuCommand("scale", 125))
    controller.dispatch_menu(MenuCommand("animation_speed", "fast"))
    controller.dispatch_menu(MenuCommand("movement_speed", "slow"))
    controller.dispatch_menu(MenuCommand("wander_intensity", "quiet"))
    controller.dispatch_menu(MenuCommand("action", ActionId.WAVE))

    assert controller.settings.wander_enabled
    assert not controller.settings.gaze_enabled
    assert controller.settings.menu_details_enabled
    assert startup.enabled
    assert controller.settings.scale_percent == 125
    assert controller.settings.wander_intensity == "quiet"
    assert controller.current_action == ActionId.WAVE
    assert hooks[0].started
    controller.shutdown()
    assert store.saved


@pytest.mark.parametrize("dismiss", ["escape", "hide", "focus-out"])
def test_cancel_scale_drag_restores_committed_geometry_and_cache(qapp, qtbot, dismiss):
    controller, store, *_ = _controller(qapp)
    try:
        control = ScaleControl(
            controller.settings.scale_percent, str,
            lambda scale: controller.dispatch_menu(MenuCommand("scale", scale)),
            on_preview=controller.preview_scale, on_cancel=controller.clear_scale_preview,
        )
        qtbot.addWidget(control)
        control.show()
        original = controller.window.geometry()
        cache = controller.window._surface_cache
        cached = len(cache), cache.bytes_used
        baseline = list(store.saved)

        control.slider.setSliderDown(True)
        for scale in (211, 225, 300):
            control.slider.setSliderPosition(scale)
            assert controller.window.scale_percent == scale
            assert (len(cache), cache.bytes_used) == cached
        assert controller.window.geometry() != original

        if dismiss == "escape":
            qtbot.keyClick(control.slider, Qt.Key.Key_Escape)
        elif dismiss == "hide":
            control.hide()
        else:
            QApplication.sendEvent(control.slider, QFocusEvent(QEvent.Type.FocusOut))

        assert controller._preview_scale_percent is None
        assert controller.settings.scale_percent == controller.window.scale_percent == 100
        assert controller.window.geometry() == original
        assert control.slider.value() == control.spinbox.value() == 100
        assert store.saved == baseline
    finally:
        controller.shutdown()


def test_application_coalesces_position_and_settings_writes_and_flushes_on_shutdown(qapp, qtbot):
    controller, store, *_ = _controller(qapp)
    try:
        writes = len(store.saved)
        controller._drag_to(QPoint(47, 83))
        controller._drag_to(QPoint(59, 92))
        controller.dispatch_menu(MenuCommand("scale", 125))
        controller.dispatch_menu(MenuCommand("animation_speed", "fast"))
        controller.dispatch_menu(MenuCommand("toggle", True, "always_on_top"))

        assert len(store.saved) == writes
        assert controller._settings_save_timer.interval() == 300
        qtbot.waitUntil(lambda: len(store.saved) == writes + 1)
        first = store.saved[-1]
        assert first == controller.settings
        assert first.screen_name and first.scale_percent == 125 and first.animation_speed == "fast"

        controller.dispatch_menu(MenuCommand("animation_speed", "slow"))
        assert controller._settings_save_timer.isActive()
        controller.shutdown()
        assert len(store.saved) == writes + 2
        assert store.saved[-1].animation_speed == "slow"
        assert not controller._settings_save_timer.isActive()
    finally:
        controller.shutdown()


def test_cold_burst_holds_displacement_until_the_required_pose_is_ready(qapp, qtbot, tmp_path, monkeypatch):
    manifest = dynamic_manifest()
    pack = write_manifest(tmp_path, manifest)
    assert dynamic_atlas().save(str(pack / "spritesheet.webp"), "WEBP")
    controller, *_ = _controller(
        qapp, pet_registry=PetRegistry(tmp_path, None),
        settings=AppSettings(pet_id=manifest["id"], sound_enabled=False),
    )
    try:
        controller.start()
        monkeypatch.setattr(controller, "_current_screen_area", lambda: Rect(0, 0, 1200, 800))
        controller._move_window(Point(45, 100))
        controller.trigger_action("dashRight")
        qtbot.waitUntil(lambda: controller._manual_burst_target is not None)
        frame = controller.window.current_frame
        target = controller._manual_burst_target
        origin = controller._pet_position()
        assert target is not None and target != origin

        controller.animation_timer.stop()
        monkeypatch.setattr(controller.catalog, "streams_action", lambda action: True)
        scale, dpr_key, cap, _ = controller._target_surface_parameters()
        controller._preloader.retarget(scale, dpr_key / 1000, cap_to_native=cap)
        start = controller.timeline.started_ms
        now = start
        monkeypatch.setattr(controller, "_now_ms", lambda: now)
        requested = []

        def hold_request(key, *args, **kwargs):
            requested.append((key, args, kwargs))

        with monkeypatch.context() as cold:
            cold.setattr(controller._preloader, "ready_frame", lambda *args, **kwargs: None)
            cold.setattr(controller._preloader, "request_frame", hold_request)
            for elapsed in (270, 405, 540):
                now = start + elapsed
                controller._advance_manual(now)
                assert controller._pet_position() == origin
            assert controller.window.current_frame is frame
            key, args, kwargs = requested[-1]
            assert key[3] == 6 and controller._stream_request[0] == key

        controller._preloader.request_frame(key, *args, **kwargs)
        qtbot.waitUntil(lambda: controller._pet_position() == target)
        assert controller.window.current_frame.identity == key
    finally:
        controller.shutdown()


def test_streamed_clip_opens_with_a_surface_scaled_by_the_worker(qapp, qtbot, tmp_path, monkeypatch):
    manifest = dynamic_manifest()
    pack = write_manifest(tmp_path, manifest)
    assert dynamic_atlas().save(str(pack / "spritesheet.webp"), "WEBP")
    controller, *_ = _controller(
        qapp, pet_registry=PetRegistry(tmp_path, None),
        settings=AppSettings(pet_id=manifest["id"], sound_enabled=False, scale_percent=300),
    )
    try:
        gui_thread = get_ident()
        render_threads = []
        render = controller.catalog.preload_frame
        scale = controller.window._scaled_surface
        set_frame = controller.window.set_frame

        def record_render(*args, **kwargs):
            render_threads.append(get_ident())
            return render(*args, **kwargs)

        def check_scale(frame, *args, **kwargs):
            assert frame.identity[1] != "hello"
            return scale(frame, *args, **kwargs)

        def check_presentation(*args, **kwargs):
            assert get_ident() == gui_thread
            return set_frame(*args, **kwargs)

        monkeypatch.setattr(controller.catalog, "streams_action", lambda action: action == "hello")
        monkeypatch.setattr(controller.catalog, "preload_frame", record_render)
        monkeypatch.setattr(controller.window, "_scaled_surface", check_scale)
        monkeypatch.setattr(controller.window, "set_frame", check_presentation)
        controller.start()
        controller.trigger_action("hello")
        qtbot.waitUntil(lambda: controller.window.current_frame.identity[1] == "hello")
        assert render_threads and gui_thread not in render_threads
        assert controller.window.scale_percent == 300
    finally:
        controller.shutdown()


@pytest.fixture
def strip_app(qapp, tmp_path):
    manifest = dynamic_manifest("opening")
    manifest["pixelRatio"] = 2
    strips = [f"row{row}.webp" for row in range(6)]
    manifest["atlases"]["character"] = dict(path=strips[0], rowStrips=strips, cellWidth=8, cellHeight=8)
    for name, action in manifest["actions"].items():
        action.pop("frameDurations", None)
        action["frameMs"] = 18
        if name == "rest":
            action["frameCount"] = 8
        elif name.startswith("walk"):
            action["frameCount"] = 16
        if name == "hello":
            action["layers"][0]["row"] = 3
        for layer in action["layers"]:
            layer.update(anchorX=4, anchorY=8)
    directory = write_manifest(tmp_path, manifest)
    for row, strip in enumerate(strips):
        image = QImage(64, 8, QImage.Format.Format_RGBA8888)
        image.fill(QColor(100, 30 * row, 90))
        image.setPixelColor(1, 0, Qt.GlobalColor.transparent)
        assert image.save(str(directory / strip), "WEBP", 100)
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None),
                          settings=AppSettings(pet_id="opening", sound_enabled=False, gaze_enabled=False))
    try:
        yield app
    finally:
        app.shutdown()


def test_start_warms_eight_idle_cells_from_decoded_row_and_starts_clock_after_paint(strip_app, monkeypatch):
    app = strip_app
    clock = [1500]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    original = app.window.flush_opening_pose

    def paint():
        original()
        clock[0] += 350

    monkeypatch.setattr(app.window, "flush_opening_pose", paint)
    monkeypatch.setattr(app.catalog._atlas_cache, "_read_strip",
                        lambda *args: pytest.fail("startup decoded the idle row twice"))
    app.start()
    assert app.timeline.action == "rest" and app.timeline.started_ms == 1850
    assert app._animation_deadline == 1868
    for i in range(8):
        key = app.catalog.strip_surface_key("rest", i)
        assert app._preloader.is_frame_cached(key, app.settings.scale_percent, app.window.devicePixelRatioF())


@pytest.mark.parametrize("reported", [None, PreloadCancelled("retargeted")])
def test_stream_opening_requires_exact_pixels_before_start(strip_app, monkeypatch, reported):
    app = strip_app
    app.start()
    app.animation_timer.stop()
    requests = []
    monkeypatch.setattr(app._preloader, "request_opening_strip_batch",
                        lambda key, decode, payload, *args, **kwargs: requests.append(payload))
    monkeypatch.setattr(app, "_queue_strip_batches", lambda *args, **kwargs: None)
    original = app.catalog.rendered_frame

    def guarded(action, *args):
        assert action != "hello", "cold opening reached the synchronous GUI renderer"
        return original(action, *args)

    monkeypatch.setattr(app.catalog, "rendered_frame", guarded)
    app.trigger_action("hello")
    assert app._pending_playback is PlaybackOwner.MANUAL
    app._on_preload_finished(app._preloader.generation, requests[0], reported)
    assert app._pending_playback is None and app.behavior.current_action is None
    assert app.timeline.action == "rest" and app.window.current_frame.identity[1] == "rest"


def test_stream_opening_reissues_at_changed_scale_and_ignores_old_completion(strip_app, monkeypatch, qtbot):
    app = strip_app
    app.start()
    opening = app._preloader.request_opening_strip_batch
    requests = []

    def record(key, decode, payload, *args, **kwargs):
        requests.append(payload)
        if len(requests) > 1:
            return opening(key, decode, payload, *args, **kwargs)

    monkeypatch.setattr(app._preloader, "request_opening_strip_batch", record)
    monkeypatch.setattr(app, "_queue_strip_batches", lambda *args, **kwargs: None)
    app.trigger_action("hello")
    prior, = requests
    app._settings = replace(app.settings, scale_percent=150)
    app._preloader.retarget(150, app.window.devicePixelRatioF())
    app._on_preload_finished(app._preloader.generation, prior, PreloadCancelled("scale changed"))
    assert len(requests) == 2 and requests[-1].token > prior.token
    app._on_preload_finished(app._preloader.generation, prior, None)
    assert app._pending_transaction is requests[-1]
    qtbot.waitUntil(lambda: app._pending_transaction is None)
    assert app.timeline.action == "hello" and app.window.scale_percent == 150


def test_mirrored_travel_joins_both_prefetched_rows_and_only_queues_at_row_boundaries(
    strip_app, qtbot, monkeypatch,
):
    app = strip_app
    clock = [1000]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    app.start()
    app.animation_timer.stop()
    started = {row: Event() for row in (1, 2)}
    release = Event()
    rows = []
    cache = app.catalog._atlas_cache
    decode = cache.decode_strip_transient
    present = app.window._present_current_frame

    def slow_decode(atlas, row):
        if row in started:
            rows.append(row)
            started[row].set()
            assert release.wait(5)
        return decode(atlas, row)

    def slow_first_present():
        if app.window.current_frame.identity[1] == "walkLeft":
            clock[0] += 200
        present()

    monkeypatch.setattr(cache, "decode_strip_transient", slow_decode)
    monkeypatch.setattr(app.window, "_present_current_frame", slow_first_present)
    try:
        app._prefetch_action_opening("walkRight")
        assert all(event.wait(2) for event in started.values())
        app.trigger_action("walkLeft")
        assert app._pending_playback is PlaybackOwner.MANUAL
    finally:
        release.set()
    qtbot.waitUntil(lambda: app._pending_playback is None)
    app.animation_timer.stop()
    assert app.timeline.started_ms == 1200
    assert app._animation_deadline == 1218
    assert app._active_strip_action == ("walkRight", None)
    assert sorted(rows) == [1, 2]
    monkeypatch.setattr(app.window, "_present_current_frame", present)
    queued = []
    monkeypatch.setattr(app, "_queue_strip_batches", lambda act, index, *args, **kwargs: queued.append(index))
    for index in range(16):
        assert app._show_action_frame("walkLeft", index)
    assert queued == [8]


def test_late_strip_paints_current_pose_before_the_next_source_deadline(strip_app, qtbot, monkeypatch):
    app = strip_app
    clock = [1000]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    started, release = Event(), Event()
    cache = app.catalog._atlas_cache
    read = cache.decode_strip_transient
    shown = []
    show = app._show_frame

    def read_with_delay(atlas, row):
        if row == 2:
            started.set()
            assert release.wait(5)
        return read(atlas, row)

    def observe(frame, **kwargs):
        show(frame, **kwargs)
        shown.append((frame.identity[1], frame.identity[3], clock[0]))

    monkeypatch.setattr(cache, "decode_strip_transient", read_with_delay)
    monkeypatch.setattr(app, "_show_frame", observe)
    try:
        app.start()
        app.trigger_action("walkRight")
        qtbot.waitUntil(lambda: app.timeline.action == "walkRight")
        assert started.wait(2)
        clock[0] += 8 * 18
        app._animation_tick()
        assert app._stream_request is not None and app._animation_deadline == clock[0] + 18
        app.animation_timer.stop()
        # Arrival is two milliseconds before pose 9. Only timer wakes snap forward.
        clock[0] += 16
        release.set()
        qtbot.waitUntil(lambda: ("walkRight", 8, clock[0]) in shown)
    finally:
        release.set()


def test_cold_transition_requests_destination_at_logical_swap_frame(qapp, tmp_path, monkeypatch):
    manifest = dynamic_manifest()
    alternate = {**manifest["forms"]["default"], "label": "Alternate", "idleAction": "alternateIdle"}
    manifest["forms"]["alternate"] = alternate
    manifest["actions"]["alternateIdle"] = {
        **manifest["actions"]["rest"], "layers": [{**manifest["actions"]["rest"]["layers"][0], "row": 2}],
    }
    manifest["formTransitionEffect"] = {"action": "manualShowcase", "swapFrame": 1}
    pack = write_manifest(tmp_path, manifest)
    atlas = dynamic_atlas()
    atlas.setPixelColor(5, 2 * 208 + 5, QColor("blue"))
    assert atlas.save(str(pack / "spritesheet.webp"), "WEBP")
    controller, *_ = _controller(
        qapp, pet_registry=PetRegistry(tmp_path, None),
        settings=AppSettings(pet_id=manifest["id"], sound_enabled=False),
    )
    try:
        controller.start()
        controller.dispatch_menu(MenuCommand("form", "alternate"))
        old_frame = controller.window.current_frame
        assert old_frame.identity[1] == "formTransitionEffect"
        start = controller.timeline.started_ms

        monkeypatch.setattr(controller.catalog, "streams_action", lambda action: action == "manualShowcase")
        ready = {}
        monkeypatch.setattr(controller._preloader, "ready_frame", lambda key, *args, **kwargs: ready.get(key))
        pending = {}
        monkeypatch.setattr(controller._preloader, "request_frame", lambda key, render, *args, **kw: pending.update({key: render}))
        controller._advance_manual(start + 140)
        assert controller.window.current_frame is old_frame
        key = next(iter(pending))
        assert key[2:6] == ("default", "alternate", "manualShowcase", 1)

        frame = pending[key]()
        dpr = controller.window.devicePixelRatioF()
        scale = controller.settings.scale_percent
        surface = scale_surface(frame, scale, dpr)
        ready[key] = frame, surface, window_mask_image(frame, surface, scale, dpr)

        def unexpected_gui_scaling(*args, **kwargs):
            pytest.fail("a ready frame was scaled on the GUI thread")

        monkeypatch.setattr(controller.window, "_scaled_surface", unexpected_gui_scaling)
        controller._advance_manual(start + 141)
        assert controller.window.current_frame is frame
        assert frame.body_image.pixelColor(5, 5).blue() > frame.body_image.pixelColor(5, 5).red()
    finally:
        controller.shutdown()


def test_remaining_menu_commands_hook_digit_and_activation(qapp):
    about = []
    controller, _, _, hooks, _ = _controller(qapp)
    controller._about_dialog = lambda parent, title, message: about.append((title, message))
    controller.start(startup=True)

    controller.dispatch_menu(MenuCommand("look", 90.0))
    assert (
        controller.window.current_frame.body_image
        == controller.catalog.look_frame(90.0).image
    )
    controller.dispatch_menu(MenuCommand("toggle", False, "hover_digits_enabled"))
    assert not hooks[0].enabled
    controller.dispatch_menu(MenuCommand("toggle", False, "always_on_top"))
    controller.dispatch_menu(MenuCommand("toggle", False, "wander_enabled"))
    controller.dispatch_menu(MenuCommand("center"))
    controller.dispatch_menu(MenuCommand("about"))
    assert about == [
        ("关于桌面灵伴", "桌面灵伴 3.9.8\n可用宠物：4（南宫婉Q版、十一、宋玉、紫灵）")
    ]

    hooks[0].digit_pressed.emit(4)
    assert controller.current_action == ActionId.WAVE
    controller.trigger_action(ActionId.RANDOM)
    controller.trigger_action(ActionId.IDLE)
    controller.handle_ipc_command("activate")
    assert controller.window.isVisible()

    with pytest.raises(ValueError):
        controller.dispatch_menu(MenuCommand("unknown"))
    with pytest.raises(ValueError):
        controller.dispatch_menu(MenuCommand("toggle", True, "unknown"))
    with pytest.raises(ValueError):
        controller.trigger_action("broken")
    controller.shutdown()

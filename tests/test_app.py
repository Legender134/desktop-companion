from threading import get_ident

import pytest
from PySide6.QtCore import QEvent, QPoint, Qt
from PySide6.QtGui import QColor, QFocusEvent
from PySide6.QtWidgets import QApplication

from shiyi_desktop_pet.async_preloader import scale_surface, window_mask_image
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.pet_registry import PetRegistry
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
        ("ziling", ("idle", "moveRight", "moveLeft", *("salute",) * 6)),
        ("songyu", ("idle", "moveRight", "moveLeft", *("blowTea",) * 6)),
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
        for digit, action in enumerate(slot_actions, start=1):
            hooks[0].digit_pressed.emit(digit)
            assert controller.current_action == action
            assert f"{digit}={controller.catalog.definition(action).label}" in details

        hooks[0].digit_pressed.emit(0)
        assert controller.current_action in controller.catalog.showcase_actions()
        assert "0=按权重随机" in details

        with pytest.raises(ValueError):
            controller._digit_pressed(10)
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


def test_cold_burst_visual_does_not_delay_travel_boundaries(qapp, tmp_path, monkeypatch):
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
        frame = controller.window.current_frame
        target = controller._manual_burst_target
        origin = controller._pet_position()
        assert target is not None and target != origin

        monkeypatch.setattr(controller.catalog, "streams_action", lambda action: True)
        monkeypatch.setattr(controller._preloader, "ready_frame", lambda *args: None)
        requested = []
        monkeypatch.setattr(controller._preloader, "request_frame", lambda key, *args, **kw: requested.append(key))
        start = controller.timeline.started_ms
        controller._advance_manual(start + 270)
        assert controller._pet_position() == origin
        controller._advance_manual(start + 405)
        assert origin.x < controller._pet_position().x < target.x
        controller._advance_manual(start + 540)
        assert controller._pet_position() == target
        assert controller.window.current_frame is frame
        assert requested[-1][3] == 6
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
        monkeypatch.setattr(controller._preloader, "ready_frame", lambda key, *args: ready.get(key))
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
        ("关于桌面灵伴", "桌面灵伴 3.8.0\n可用宠物：4（南宫婉Q版、十一、宋玉、紫灵）")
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

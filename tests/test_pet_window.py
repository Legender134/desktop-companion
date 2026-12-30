from pathlib import Path
import subprocess
import sys

import pytest
from PySide6.QtCore import QEvent, QPoint, QPointF, QRect, QSizeF, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage, QMouseEvent, QPainter

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.models import ActionId, RenderedFrame
from shiyi_desktop_pet.pet_window import PetWindow
from test_settings_v11_and_multipet_lifecycle import desktop


def _body_frame() -> RenderedFrame:
    body = QImage(192, 208, QImage.Format.Format_RGBA8888)
    body.fill(QColor(60, 120, 200, 255))
    return RenderedFrame(
        image=body,
        body_image=body,
        body_rect=QRect(0, 0, 192, 208),
        anchor=QPoint(96, 208),
        identity=("body",),
    )


def _wide_effect_frame() -> RenderedFrame:
    body = _body_frame().body_image
    image = QImage(576, 208, QImage.Format.Format_RGBA8888)
    image.fill(QColor(180, 80, 220, 255))
    return RenderedFrame(
        image=image,
        body_image=body,
        body_rect=QRect(192, 0, 192, 208),
        anchor=QPoint(288, 208),
        identity=("wide-effect",),
    )


def test_expanded_effect_frame_preserves_body_anchor(qtbot):
    window = PetWindow(AnimationCatalog.load_default())
    qtbot.addWidget(window)
    window.move(400, 300)
    window.set_frame(_body_frame(), 100, preserve_anchor=False)
    anchor_before = window.mapToGlobal(window.current_frame.anchor)

    window.set_frame(_wide_effect_frame(), 100)

    assert window.mapToGlobal(window.current_frame.anchor) == anchor_before
    assert window.width() > 192
    assert window.pet_size() == QSizeF(192, 208)


def test_opaque_effect_pixels_do_not_emit_body_mouse_intents(qtbot):
    window = PetWindow(AnimationCatalog.load_default())
    qtbot.addWidget(window)
    window.set_frame(_wide_effect_frame(), 100, preserve_anchor=False)
    events = []
    window.action_requested.connect(lambda action: events.append(("action", action)))
    window.drag_started.connect(lambda: events.append(("started", None)))
    window.drag_moved.connect(lambda target: events.append(("moved", target)))
    window.drag_finished.connect(lambda target: events.append(("finished", target)))
    effect = QPointF(40, 100)
    body = QPointF(232, 100)
    threshold = QGuiApplication.styleHints().startDragDistance()

    assert window.mask().contains(effect.toPoint())
    assert not window.body_hit_test(effect)
    assert window.body_hit_test(body)

    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            effect,
            effect,
            Qt.MouseButton.MiddleButton,
            Qt.MouseButton.MiddleButton,
        )
    )
    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            effect,
            effect,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    effect_move = effect + QPointF(threshold + 1, 0)
    window.mouseMoveEvent(
        _mouse_event(
            QEvent.Type.MouseMove,
            effect_move,
            effect_move,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseReleaseEvent(
        _mouse_event(
            QEvent.Type.MouseButtonRelease,
            effect_move,
            effect_move,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )
    assert events == []

    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            body,
            body,
            Qt.MouseButton.MiddleButton,
            Qt.MouseButton.MiddleButton,
        )
    )
    assert events == [("action", ActionId.RANDOM)]

    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            body,
            body,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    body_move = body + QPointF(threshold + 1, 0)
    window.mouseMoveEvent(
        _mouse_event(
            QEvent.Type.MouseMove,
            body_move,
            body_move,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseReleaseEvent(
        _mouse_event(
            QEvent.Type.MouseButtonRelease,
            body_move,
            body_move,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )
    assert [kind for kind, _ in events[1:]] == ["started", "moved", "finished"]


def test_window_uses_frame_mask_and_emits_mouse_intents(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frames(ActionId.IDLE)[0], scale_percent=100)

    assert (window.width(), window.height()) == (192, 208)
    assert not window.mask().isEmpty()

    with qtbot.waitSignal(window.action_requested) as signal:
        qtbot.mouseDClick(window, Qt.LeftButton, pos=QPoint(96, 150))
    assert signal.args == [ActionId.JUMP]

    with qtbot.waitSignal(window.action_requested) as signal:
        qtbot.mouseClick(window, Qt.MiddleButton, pos=QPoint(96, 150))
    assert signal.args == [ActionId.RANDOM]

    with qtbot.waitSignal(window.menu_requested):
        qtbot.mouseClick(window, Qt.RightButton, pos=QPoint(96, 150))

    drag_events = []
    window.drag_started.connect(lambda: drag_events.append(("started", None)))
    window.drag_moved.connect(lambda target: drag_events.append(("moved", target)))
    window.drag_finished.connect(lambda target: drag_events.append(("finished", target)))
    qtbot.mousePress(window, Qt.LeftButton, pos=QPoint(96, 150))
    assert drag_events == []
    qtbot.mouseMove(window, pos=QPoint(110, 160))
    qtbot.mouseRelease(window, Qt.LeftButton, pos=QPoint(110, 160))
    target = window.mapToGlobal(QPoint(14, 10))
    assert drag_events == [("started", None), ("moved", target), ("finished", target)]


def test_single_left_click_emits_delayed_random_response_without_drag(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frames(ActionId.IDLE)[0], scale_percent=100)

    with qtbot.waitSignal(
        window.action_requested,
        timeout=QGuiApplication.styleHints().mouseDoubleClickInterval() + 500,
    ) as signal:
        qtbot.mouseClick(window, Qt.LeftButton, pos=QPoint(96, 150))

    assert signal.args == [ActionId.RANDOM]


def test_another_intent_can_discard_the_delayed_click(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frame(ActionId.IDLE, 0), scale_percent=100)

    qtbot.mouseClick(window, Qt.MouseButton.LeftButton, pos=QPoint(96, 150))
    assert window._single_click_timer.isActive()
    window.cancel_pending_click()
    assert not window._single_click_timer.isActive()


def test_mask_and_size_follow_frame_scale(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)

    first = catalog.rendered_frames(ActionId.IDLE)[0]
    second = catalog.rendered_frames(ActionId.WAVE)[1]
    window.set_frame(first, scale_percent=75)
    first_mask = window.mask()
    assert (window.width(), window.height()) == (144, 156)
    assert first_mask.boundingRect().right() < window.width()
    assert first_mask.boundingRect().bottom() < window.height()

    window.set_frame(second, scale_percent=150)
    assert (window.width(), window.height()) == (288, 312)
    assert not window.mask().isEmpty()
    assert window.current_frame is second
    assert window.scale_percent == 150


def test_mask_excludes_a_transparent_pixel_and_includes_an_opaque_pixel(qtbot):
    catalog = AnimationCatalog.load_default()
    frame = catalog.rendered_frames(ActionId.IDLE)[0]
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(frame, scale_percent=100)

    transparent = None
    opaque = None
    for y in range(frame.image.height()):
        for x in range(frame.image.width()):
            point = QPoint(x, y)
            if frame.image.pixelColor(x, y).alpha() == 0 and transparent is None:
                transparent = point
            if frame.image.pixelColor(x, y).alpha() == 255 and opaque is None:
                opaque = point
            if transparent is not None and opaque is not None:
                break
        if transparent is not None and opaque is not None:
            break

    assert transparent is not None and not window.mask().contains(transparent)
    assert opaque is not None and window.mask().contains(opaque)


def test_drag_target_uses_global_mouse_position_minus_press_offset(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frames(ActionId.IDLE)[0], scale_percent=100)
    window.move(320, 240)
    window.show()

    press_position = QPoint(80, 120)
    move_position = QPoint(105, 145)
    qtbot.mousePress(window, Qt.LeftButton, pos=press_position)
    with qtbot.waitSignal(window.drag_moved) as moved:
        qtbot.mouseMove(window, pos=move_position)

    expected = window.mapToGlobal(move_position) - press_position
    assert moved.args == [expected]
    qtbot.mouseRelease(window, Qt.LeftButton, pos=move_position)


def _mouse_event(
    event_type: QEvent.Type,
    local: QPointF,
    global_position: QPointF,
    button: Qt.MouseButton,
    buttons: Qt.MouseButton,
) -> QMouseEvent:
    return QMouseEvent(
        event_type,
        local,
        global_position,
        button,
        buttons,
        Qt.KeyboardModifier.NoModifier,
    )


def test_realistic_double_click_emits_only_jump_and_no_drag_transaction(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frames(ActionId.IDLE)[0], scale_percent=100)
    events = []
    window.drag_started.connect(lambda: events.append("drag_started"))
    window.drag_moved.connect(lambda target: events.append(("drag_moved", target)))
    window.drag_finished.connect(lambda target: events.append(("drag_finished", target)))
    window.action_requested.connect(lambda action: events.append(("action", action)))
    local = QPointF(96.0, 150.0)
    global_position = QPointF(416.0, 390.0)

    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            local,
            global_position,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseReleaseEvent(
        _mouse_event(
            QEvent.Type.MouseButtonRelease,
            local,
            global_position,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )
    assert window.body_click_pending
    window.mouseDoubleClickEvent(
        _mouse_event(
            QEvent.Type.MouseButtonDblClick,
            local,
            global_position,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseReleaseEvent(
        _mouse_event(
            QEvent.Type.MouseButtonRelease,
            local,
            global_position,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )

    qtbot.wait(QGuiApplication.styleHints().mouseDoubleClickInterval() + 50)

    assert events == [("action", ActionId.JUMP)]
    assert not window.body_click_pending


def test_moving_window_beneath_stationary_pointer_preserves_one_body_click(qtbot):
    window = PetWindow(AnimationCatalog.load_default())
    qtbot.addWidget(window)
    window.set_frame(_body_frame(), 100)
    clicks, drags = [], []
    window.body_clicked.connect(clicks.append)
    window.drag_started.connect(lambda: drags.append(True))
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    local, cursor = QPointF(80, 80), QPointF(380, 200)
    window.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, local, cursor, left, left))
    assert window.body_click_pending
    shift = QPointF(QGuiApplication.styleHints().startDragDistance() + 5, 0)
    window.move(window.pos() + shift.toPoint())
    window.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, local - shift, cursor, none, left))
    window.mouseReleaseEvent(_mouse_event(QEvent.Type.MouseButtonRelease, local - shift, cursor, left, none))
    assert window.body_click_pending and not drags and not clicks
    window._single_click_timer.stop()
    window._confirm_single_click()
    assert not window.body_click_pending and not drags and len(clicks) == 1


@pytest.mark.parametrize("cancel", ["hide", "minimize", "close"])
def test_disappearing_window_releases_delayed_body_click(qtbot, cancel):
    window = PetWindow(AnimationCatalog.load_default())
    qtbot.addWidget(window)
    window.set_frame(_body_frame(), 100)
    window.show()
    qtbot.mouseClick(window, Qt.MouseButton.LeftButton, pos=QPoint(80, 80))
    assert window.body_click_pending
    {"hide": window.hide, "minimize": window.showMinimized, "close": window.close}[cancel]()
    assert not window.body_click_pending and not window._single_click_timer.isActive()


def test_sub_threshold_jitter_double_click_emits_only_jump(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frames(ActionId.IDLE)[0], scale_percent=100)
    events = []
    window.drag_started.connect(lambda: events.append("drag_started"))
    window.drag_moved.connect(lambda target: events.append(("drag_moved", target)))
    window.drag_finished.connect(lambda target: events.append(("drag_finished", target)))
    window.action_requested.connect(lambda action: events.append(("action", action)))
    threshold = QGuiApplication.styleHints().startDragDistance()
    assert threshold > 0
    jitter = max(0.5, threshold - 1.0)
    press_local = QPointF(96.0, 150.0)
    press_global = QPointF(416.0, 390.0)
    jitter_local = press_local + QPointF(jitter, 0.0)
    jitter_global = press_global + QPointF(jitter, 0.0)

    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            press_local,
            press_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseMoveEvent(
        _mouse_event(
            QEvent.Type.MouseMove,
            jitter_local,
            jitter_global,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseReleaseEvent(
        _mouse_event(
            QEvent.Type.MouseButtonRelease,
            jitter_local,
            jitter_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )
    window.mouseDoubleClickEvent(
        _mouse_event(
            QEvent.Type.MouseButtonDblClick,
            jitter_local,
            jitter_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseReleaseEvent(
        _mouse_event(
            QEvent.Type.MouseButtonRelease,
            jitter_local,
            jitter_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )

    qtbot.wait(QGuiApplication.styleHints().mouseDoubleClickInterval() + 50)

    assert jitter < threshold
    assert events == [("action", ActionId.JUMP)]


def test_movement_reaching_platform_threshold_starts_one_drag(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frames(ActionId.IDLE)[0], scale_percent=100)
    events = []
    window.drag_started.connect(lambda: events.append(("started", None)))
    window.drag_moved.connect(lambda target: events.append(("moved", target)))
    window.drag_finished.connect(lambda target: events.append(("finished", target)))
    threshold = QGuiApplication.styleHints().startDragDistance()
    assert threshold > 0
    press_local = QPointF(40.25, 60.25)
    press_global = QPointF(340.25, 260.25)
    move_local = press_local + QPointF(float(threshold), 0.0)
    move_global = press_global + QPointF(float(threshold), 0.0)
    target = (move_global - press_local).toPoint()

    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            press_local,
            press_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseMoveEvent(
        _mouse_event(
            QEvent.Type.MouseMove,
            move_local,
            move_global,
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseReleaseEvent(
        _mouse_event(
            QEvent.Type.MouseButtonRelease,
            move_local,
            move_global,
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.NoButton,
        )
    )

    assert events == [("started", None), ("moved", target), ("finished", target)]


@pytest.mark.parametrize("cancel", ["hide", "minimize", "ungrab", "no-button"])
@pytest.mark.parametrize("dragging", [False, True], ids=["pressed", "dragging"])
def test_capture_cancellation_ends_instance_drag_and_requires_held_left_button(desktop, cancel, dragging):
    start, _, _ = desktop
    pet = start().primary_instance
    window = pet.window
    window.set_frame(_body_frame(), 100, preserve_anchor=False)
    point = QPointF(80, 80)
    moved = point + QPointF(QGuiApplication.styleHints().startDragDistance() + 2, 0)
    left, none = Qt.MouseButton.LeftButton, Qt.MouseButton.NoButton
    starts = []
    window.drag_started.connect(lambda: starts.append(True))
    window.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, point, point, left, left))
    assert window._pending_press_offset is not None
    assert window.body_click_pending
    if dragging:
        window.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, moved, moved, none, left))
        assert pet.behavior.mode == BehaviorMode.DRAGGING
        assert not window.body_click_pending
    if cancel == "hide":
        window.hide()
        window.show()
    elif cancel == "minimize":
        window.showMinimized()
        window.showNormal()
    elif cancel == "ungrab":
        window.event(QEvent(QEvent.Type.UngrabMouse))
    if cancel != "no-button":
        assert not window._drag_active and window._pending_press_offset is None
        assert pet.behavior.mode != BehaviorMode.DRAGGING
    window.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, moved, moved, none, none))
    assert starts == ([True] if dragging else [])
    assert not window.body_click_pending
    assert pet.behavior.mode != BehaviorMode.DRAGGING
    assert not window._drag_active and window._pending_press_offset is None


def test_hide_during_drag_start_cleanup_cancels_move_and_behavior(desktop, monkeypatch):
    start, _, _ = desktop
    pet = start().primary_instance
    window = pet.window
    window.set_frame(_body_frame(), 100, preserve_anchor=False)
    moves = []
    window.drag_moved.connect(moves.append)
    pos = QPointF(80, 80)
    beyond_threshold = pos + QPointF(QGuiApplication.styleHints().startDragDistance() + 2, 0)
    left = Qt.MouseButton.LeftButton
    window.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, pos, pos, left, left))
    with monkeypatch.context() as patch:
        patch.setattr(pet, "_hard_cancel_runtime", window.hide)
        window.mouseMoveEvent(_mouse_event(QEvent.Type.MouseMove, beyond_threshold, beyond_threshold,
                                           Qt.MouseButton.NoButton, left))
    assert window.isHidden() and window.active_drag_press is None
    assert pet.behavior.mode != BehaviorMode.DRAGGING and not moves


@pytest.mark.skipif(sys.platform != "win32", reason="requires Windows native message handling")
def test_native_windows_mouse_capture(tmp_path):
    # The Windows QPA plugin needs a mapped HWND to take automatic capture.
    probe = Path(__file__).with_name("win32_capture_cases.py")
    result = subprocess.run(
        [sys.executable, str(probe), str(tmp_path / "native")],
        capture_output=True, text=True, errors="replace", timeout=60,
        creationflags=subprocess.CREATE_NO_WINDOW,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_fractional_drag_subtracts_before_rounding(qtbot):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)
    window.set_frame(_body_frame(), scale_percent=100)
    events = []
    window.drag_started.connect(lambda: events.append(("started", None)))
    window.drag_moved.connect(lambda target: events.append(("moved", target)))

    window.mousePressEvent(
        _mouse_event(
            QEvent.Type.MouseButtonPress,
            QPointF(10.6, 20.6),
            QPointF(100.6, 200.6),
            Qt.MouseButton.LeftButton,
            Qt.MouseButton.LeftButton,
        )
    )
    window.mouseMoveEvent(
        _mouse_event(
            QEvent.Type.MouseMove,
            QPointF(40.4, 60.4),
            QPointF(130.4, 240.4),
            Qt.MouseButton.NoButton,
            Qt.MouseButton.LeftButton,
        )
    )

    assert events == [("started", None), ("moved", QPoint(120, 220))]


def test_preview_scale_uses_current_surface_without_rehydrating(qtbot, monkeypatch):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)

    rehydrate_calls = []

    def fail_rehydrate(frame):
        rehydrate_calls.append(frame)
        raise AssertionError("preview=True must not call rehydrate_frame")

    monkeypatch.setattr(catalog, "rehydrate_frame", fail_rehydrate)

    compact_img = QImage(96, 104, QImage.Format.Format_ARGB32_Premultiplied)
    compact_img.fill(QColor(40, 120, 220, 255))
    compact = RenderedFrame(
        image=compact_img,
        body_image=compact_img,
        body_rect=QRect(0, 0, 192, 208),
        anchor=QPoint(96, 208),
        identity=("shiyi", ActionId.IDLE, "full", 0, ()),
        pixel_ratio=1.0,
        native_size=(192, 208),
    )
    window.set_frame(compact, 100, preserve_anchor=False, prescaled=compact_img)
    window.set_frame(compact, 50, preserve_anchor=False, preview=True)
    window.set_frame(compact, 150, preserve_anchor=False, preview=True)

    assert rehydrate_calls == []
    assert (window.width(), window.height()) == (288, 312)
    assert window._preview_base_image is compact_img


def test_rehydration_respects_media_blocked_and_atlas_error_handler(qtbot, monkeypatch):
    from shiyi_desktop_pet._animation_atlas import AtlasFrameError

    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)

    compact_img = QImage(96, 104, QImage.Format.Format_ARGB32_Premultiplied)
    compact_img.fill(QColor(80, 160, 200, 255))
    compact = RenderedFrame(
        image=compact_img,
        body_image=compact_img,
        body_rect=QRect(0, 0, 192, 208),
        anchor=QPoint(96, 208),
        identity=("shiyi", ActionId.IDLE, "full", 0, ()),
        pixel_ratio=1.0,
        native_size=(192, 208),
    )

    rehydrate_calls = []

    def broken_rehydrate(frame):
        rehydrate_calls.append(frame)
        raise AtlasFrameError("main", ValueError("corrupted strip"))

    monkeypatch.setattr(catalog, "rehydrate_frame", broken_rehydrate)

    # 1. When pack media is blocked, rehydration is skipped completely and SurfaceCache is not poisoned.
    window.media_blocked_supplier = lambda: True
    window.set_frame(compact, 150, preserve_anchor=False)
    assert rehydrate_calls == []
    assert window._surface_cache.get(compact.identity, 150, max(1.0, float(window.devicePixelRatioF()))) is None

    # 2. When unblocked, AtlasFrameError is routed to atlas_error_handler instead of escaping.
    caught = []
    window.media_blocked_supplier = lambda: False
    window.atlas_error_handler = caught.append
    window.set_frame(compact, 150, preserve_anchor=False)
    assert len(rehydrate_calls) == 1
    assert len(caught) == 1 and caught[0].atlas_id == "main"

    # 3. DevicePixelRatioChange event never lets AtlasFrameError escape into Qt's C++ loop.
    window.show()
    previous = window._scaled_image
    window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
    assert window._scaled_image is previous
    qtbot.waitUntil(lambda: len(caught) == 2)


def _mirror_strip_catalog(tmp_path):
    from shiyi_desktop_pet.models import (
        ActionRole,
        AnimationSpec,
        PetActionDefinition,
        PetActionLayerDefinition,
        PetAtlasDefinition,
        PetDefinition,
        PetFormDefinition,
    )

    strip_path = tmp_path / "strip.webp"
    strip = QImage(128, 64, QImage.Format.Format_ARGB32_Premultiplied)
    strip.fill(Qt.GlobalColor.transparent)
    painter = QPainter(strip)
    painter.fillRect(0, 0, 32, 64, QColor(40, 80, 160))
    painter.fillRect(64, 0, 32, 64, QColor(180, 50, 30))
    painter.end()
    assert strip.save(str(strip_path), "WEBP", 100)

    atlas = PetAtlasDefinition("main", strip_path, 64, 64, (strip_path,))
    spec = AnimationSpec(row=0, frame_count=1, frame_ms=17, loops=None)
    idle_layer = PetActionLayerDefinition("main", 0, 0, 24, 64, hit_test=True)
    burst_layer = PetActionLayerDefinition("main", 0, 1, 24, 64, hit_test=True)
    idle = PetActionDefinition("idle", "idle", "Idle", 10, spec, ActionRole.IDLE, layers=(idle_layer,))
    right = PetActionDefinition(
        "burstRight", "burstRight", "Right", 0, spec, ActionRole.BURST_MOVE, layers=(burst_layer,),
    )
    left = PetActionDefinition(
        "burstLeft", "burstLeft", "Left", 0, spec, ActionRole.BURST_MOVE,
        mirror_of="burstRight", layers=(burst_layer,),
    )
    form = PetFormDefinition("default", "Default", "idle", None, None, None, "idle", ())
    definition = PetDefinition(
        "mirrorStrip", "Mirror strip", "", tmp_path / "pet.json", False, (0, 0),
        (idle, right, left), (atlas,), (form,), "default", pixel_ratio=3.0,
    )
    return AnimationCatalog.load_definition(definition)


@pytest.mark.parametrize("composed_fallback", [False, True])
def test_strip_mirror_survives_dpr_round_trip(qtbot, tmp_path, monkeypatch, composed_fallback):
    from shiyi_desktop_pet.async_preloader import scale_surface

    catalog = _mirror_strip_catalog(tmp_path)
    window = PetWindow(catalog, use_window_mask=False)
    qtbot.addWidget(window)
    dpr = [1.75]
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: dpr[0])
    right = catalog.rendered_frame("burstRight", 0)
    left = catalog.rendered_frame("burstLeft", 0)
    initial = scale_surface(right, 100, dpr[0])
    strip_frame = catalog.make_strip_rendered_frame("burstLeft", 0, "full", initial)
    canonical = catalog.strip_surface_key("burstRight", 0)
    assert canonical is not None
    assert catalog.strip_surface_key("burstLeft", 0) == canonical
    assert window._surface_cache.put(canonical, 100, dpr[0], initial)
    window.set_frame(strip_frame, 100, preserve_anchor=False, prescaled=initial)
    window.show()
    anchor = window.global_anchor()

    if composed_fallback:
        monkeypatch.setattr(catalog, "rehydrate_strip_frame", lambda frame: None)

    for current_dpr in (2.0, 1.75):
        dpr[0] = current_dpr
        window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
        qtbot.waitUntil(lambda: window._scaled_image.devicePixelRatio() == current_dpr)
        assert window.global_anchor() == anchor
        assert window.current_frame is not None
        assert window.current_frame.mirrored == (not composed_fallback)
        assert not window.body_hit_test(QPointF(4.0, 10.0))
        assert window.body_hit_test(QPointF(17.0, 10.0))
        expected = scale_surface(left if composed_fallback else right, 100, current_dpr)
        assert window._scaled_image == expected
        cached = window._surface_cache.get(canonical, 100, current_dpr)
        if composed_fallback and current_dpr == 2.0:
            assert cached is None
        else:
            assert cached == scale_surface(right, 100, current_dpr)


def test_scaled_surface_cache_separates_cpu_and_native_capped_targets(qtbot, monkeypatch):
    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: 1.0)
    frame = _body_frame()
    window.set_frame(frame, 200, preserve_anchor=False)
    assert window._scaled_image.size().width() == 384

    monkeypatch.setattr(PetWindow, "hardware_accelerated", property(lambda self: True))
    window.set_frame(frame, 200, preserve_anchor=False)
    assert window._scaled_image.size().width() == 192
    assert window._surface_cache.get(frame.identity, 200, 1.0, cap_to_native=True).width() == 192
    assert window._surface_cache.get(frame.identity, 200, 1.0, cap_to_native=False).width() == 384


def test_render_time_mirroring_flips_paint_hit_test_and_hover_snapshot(qtbot):
    from shiyi_desktop_pet.pet_presentation import HoverSnapshot, PetPresentation

    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog)
    qtbot.addWidget(window)

    # Asymmetric 100x100 image: opaque red on LEFT half (x 0..49), transparent on RIGHT half (x 50..99).
    img = QImage(100, 100, QImage.Format.Format_ARGB32_Premultiplied)
    img.fill(QColor(0, 0, 0, 0))
    painter = QPainter(img)
    painter.setCompositionMode(QPainter.CompositionMode.CompositionMode_Source)
    painter.fillRect(0, 0, 50, 100, QColor(220, 40, 40, 255))
    painter.end()

    mirrored = RenderedFrame(
        image=img,
        body_image=img,
        body_rect=QRect(0, 0, 100, 100),
        anchor=QPoint(50, 100),
        identity=("mirror-test",),
        mirrored=True,
    )
    window.set_frame(mirrored, 100, preserve_anchor=False)

    # With mirrored=True, opaque pixels appear on the RIGHT half (x=75), NOT left half (x=25)!
    assert not window.body_hit_test(QPointF(25.0, 50.0))
    assert window.body_hit_test(QPointF(75.0, 50.0))

    # Masked window flips its 1-bit alpha mask horizontally too.
    assert not window.mask().contains(QPoint(25, 50))
    assert window.mask().contains(QPoint(75, 50))

    # Paint via CPU QPainter (unmasked so QWidget.render doesn't shift mask.topLeft to (0,0))
    # to verify QPainter.scale(-1, 1) renders opaque pixels on the right!
    unmasked = PetWindow(catalog, use_window_mask=False, enable_dcomp=False)
    qtbot.addWidget(unmasked)
    unmasked.set_frame(mirrored, 100, preserve_anchor=False)
    rendered = QImage(100, 100, QImage.Format.Format_ARGB32_Premultiplied)
    rendered.fill(QColor(0, 0, 0, 0))
    unmasked.render(rendered)
    assert rendered.pixelColor(25, 50).alpha() == 0
    assert rendered.pixelColor(75, 50).alpha() > 200

    # PetPresentation.refresh_hover_snapshot respects mirrored=True and HoverSnapshot.hit_test()
    # returns cursor_hit even when width-only scale diverges at the bottom edge!
    presentation = PetPresentation(window)
    origin = window.body_global_rect().topLeft().toPoint()
    presentation.refresh_hover_snapshot(origin + QPoint(75, 50))
    assert presentation.hover_snapshot.cursor_hit is True
    presentation.refresh_hover_snapshot(origin + QPoint(25, 50))
    assert presentation.hover_snapshot.cursor_hit is False

    # Direct regression test for single-axis Y-scale bottom-edge HoverSnapshot bug:
    snap = HoverSnapshot(
        alpha=b"",
        width=100,
        height=100,
        bytes_per_line=0,
        scale=0.98,  # height * scale = 98.0 < local_y = 99.0
        window_x=0.0,
        window_y=0.0,
        visible=True,
        cursor_x=50.0,
        cursor_y=99.0,
        cursor_hit=True,
    )
    assert snap.hit_test() is True
    assert HoverSnapshot(
        alpha=b"", width=100, height=100, bytes_per_line=0, scale=0.98,
        window_x=0.0, window_y=0.0, visible=False, cursor_x=50.0, cursor_y=99.0, cursor_hit=True,
    ).hit_test() is False


def test_size_changing_commit_presents_atomically_before_set_geometry_and_forces_repaint(qtbot, monkeypatch):
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog, use_window_mask=False)
    qtbot.addWidget(window)

    idle_img = QImage(384, 496, QImage.Format.Format_ARGB32_Premultiplied)
    idle_img.fill(QColor(80, 120, 200, 255))
    wide_img = QImage(1280, 720, QImage.Format.Format_ARGB32_Premultiplied)
    wide_img.fill(QColor(200, 120, 80, 255))

    idle_frame = RenderedFrame(
        image=idle_img,
        body_image=idle_img,
        body_rect=QRect(0, 0, 384, 496),
        anchor=QPoint(192, 492),
        identity=("shiyi", ActionId.IDLE, "full", 0, ()),
        pixel_ratio=1.0,
        native_size=(384, 496),
    )
    wide_frame = RenderedFrame(
        image=wide_img,
        body_image=wide_img,
        body_rect=QRect(0, 0, 1280, 720),
        anchor=QPoint(640, 720),
        identity=("shiyi", "wideSpell", "full", 0, ()),
        pixel_ratio=1.0,
        native_size=(1280, 720),
    )

    window.set_frame(idle_frame, 100, preserve_anchor=False, prescaled=idle_img)
    window.move(800, 300)
    window.show()

    trace: list[tuple[object, ...]] = []
    orig_apply = window._apply_geometry
    orig_present = window._present_current_frame

    def traced_atomic(rect: QRect) -> bool:
        trace.append(("atomic", rect.getRect(), window.geometry().getRect()))
        return True

    def traced_apply(rect: QRect) -> None:
        if window._tick_geometry is None:
            trace.append(("setGeometry", rect.getRect()))
        orig_apply(rect)

    def traced_present() -> None:
        trace.append(("present", window._force_next_repaint, window.geometry().getRect()))
        orig_present()

    monkeypatch.setattr(window, "_present_layered_geometry_atomic", traced_atomic)
    monkeypatch.setattr(window, "_apply_geometry", traced_apply)
    monkeypatch.setattr(window, "_present_current_frame", traced_present)

    # Wide entry: 384x496 -> 1280x720 must call atomic layered update BEFORE setGeometry
    with window.presentation_tick():
        window.set_frame(wide_frame, 100, preserve_anchor=True, prescaled=wide_img)
    assert trace == [
        ("atomic", (352, 72, 1280, 720), (800, 300, 384, 496)),
        ("setGeometry", (352, 72, 1280, 720)),
        ("present", True, (352, 72, 1280, 720)),
    ]

    trace.clear()
    # Wide exit: 1280x720 -> 384x496 must also update atomically BEFORE setGeometry and force repaint
    with window.presentation_tick():
        window.set_frame(idle_frame, 100, preserve_anchor=True, prescaled=idle_img)
    assert trace == [
        ("atomic", (800, 300, 384, 496), (352, 72, 1280, 720)),
        ("setGeometry", (800, 300, 384, 496)),
        ("present", True, (800, 300, 384, 496)),
    ]


@pytest.mark.parametrize("interruption", [None, "hide", "ungrab", "nested"])
def test_first_composited_drag_presents_cleanup_at_pointer_target(qtbot, monkeypatch, interruption):
    window = PetWindow(AnimationCatalog.load_default(), use_window_mask=False)
    qtbot.addWidget(window)
    window.set_frame(_wide_effect_frame(), 100, preserve_anchor=False)
    window.move(100, 150)
    window.show()
    local = QPointF(256, 90)
    start = QPointF(window.pos()) + local
    delta = QPointF(QGuiApplication.styleHints().startDragDistance() + 17, -7)
    target = window.pet_position().toPoint() + delta.toPoint()
    left = Qt.MouseButton.LeftButton
    window.mousePressEvent(_mouse_event(QEvent.Type.MouseButtonPress, local, start, left, left))
    moves, draws, cancellations = [], [], []

    def cleanup():
        window.set_frame(_body_frame(), 100)
        if interruption == "hide":
            window.hide()
        elif interruption == "ungrab":
            window.event(QEvent(QEvent.Type.UngrabMouse))

    def move(point):
        moves.append(point)
        window.move_pet(QPointF(point))

    window.drag_started.connect(cleanup)
    window.drag_moved.connect(move)
    window.drag_cancelled.connect(lambda: cancellations.append(True))
    monkeypatch.setattr(PetWindow, "hardware_accelerated", property(lambda self: True))
    monkeypatch.setattr(window, "_present_current_frame", lambda: draws.append(window.geometry()))
    event = _mouse_event(QEvent.Type.MouseMove, local + delta, start + delta, Qt.MouseButton.NoButton, left)
    if interruption == "nested":
        with window.presentation_tick():
            window.mouseMoveEvent(event)
            assert window.presentation_active and window.frame_pending and not draws
    else:
        window.mouseMoveEvent(event)
    assert event.isAccepted() and not window.presentation_active and not window.frame_pending
    if interruption in ("hide", "ungrab"):
        assert not moves and cancellations == [True] and window.active_drag_press is None
    else:
        assert not cancellations and moves == [target]
        assert len(draws) == 1 and draws[0].topLeft() == target
        assert window.pet_position() == QPointF(target)
        window.mouseReleaseEvent(_mouse_event(
            QEvent.Type.MouseButtonRelease, local, start + delta, left, Qt.MouseButton.NoButton,
        ))
        assert window.active_drag_press is None

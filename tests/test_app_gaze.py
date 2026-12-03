from dataclasses import replace

import pytest
from PySide6.QtCore import QPoint

import shiyi_desktop_pet.app as app_module
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.settings import AppSettings

from app_support import _controller, _dynamic_catalog
from multiform_app_support import _multiform_controller


def test_cursor_stillness_triggers_autonomous_action_after_eight_seconds(qapp):
    controller, _, _, _, _ = _controller(qapp)
    controller.start(startup=True)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    now = [0]
    controller._now_ms = lambda: now[0]
    controller._last_cursor_move_ms = 0
    controller._autonomous_not_before_ms = 0

    now[0] = 7_999
    controller._autonomous_timeout()
    assert controller.current_action == ActionId.IDLE

    controller.autonomous_timer.stop()
    now[0] = 8_000
    controller._autonomous_timeout()
    assert controller.current_action in {
        ActionId.WAVE,
        ActionId.JUMP,
        ActionId.BELLY_FLOP,
        ActionId.EXPECT,
        ActionId.PATROL,
        ActionId.CURIOUS,
    }
    controller.shutdown()


def test_active_gaze_releases_to_wander_and_mouse_motion_takes_control_again(
    qapp, monkeypatch
):
    cursor = [QPoint(900, 300)]

    class ControlledCursor:
        @staticmethod
        def pos():
            return QPoint(cursor[0])

    monkeypatch.setattr("shiyi_desktop_pet.app.QCursor", ControlledCursor)
    settings = replace(
        AppSettings(), wander_enabled=True, gaze_mode="active"
    )
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    now = [100]
    controller._now_ms = lambda: now[0]
    controller._last_cursor_move_ms = 0
    controller._last_cursor_position = QPoint(cursor[0])

    controller._gaze_tick()
    assert controller.behavior.mode is BehaviorMode.GAZE
    assert not controller.wander_timer.isActive()

    now[0] = 8_000
    controller._gaze_tick()
    assert controller.behavior.mode is BehaviorMode.WANDER
    assert controller.behavior.gaze_degrees is None
    assert controller.wander_timer.isActive()

    cursor[0] = QPoint(950, 320)
    now[0] = 8_050
    controller._gaze_tick()
    assert controller.behavior.mode is BehaviorMode.GAZE
    assert controller.behavior.gaze_degrees is not None
    assert not controller.wander_timer.isActive()
    controller.shutdown()


def test_always_gaze_suppresses_wander_and_autonomous_actions(qapp, monkeypatch):
    class ControlledCursor:
        @staticmethod
        def pos():
            return QPoint(900, 300)

    monkeypatch.setattr("shiyi_desktop_pet.app.QCursor", ControlledCursor)
    settings = replace(
        AppSettings(), wander_enabled=True, gaze_mode="always"
    )
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller._now_ms = lambda: 60_000
    controller._last_cursor_move_ms = 0

    controller._gaze_tick()
    controller._schedule_wander()
    controller._schedule_autonomous()

    assert controller.behavior.mode is BehaviorMode.GAZE
    assert not controller.wander_timer.isActive()
    assert not controller.autonomous_timer.isActive()
    controller.shutdown()


def test_gaze_mode_menu_command_is_persisted_in_runtime_settings(qapp):
    controller, _, _, _, _ = _controller(qapp)

    controller.dispatch_menu(MenuCommand("gaze_mode", "always"))

    assert controller.settings.gaze_mode == "always"
    with pytest.raises(ValueError, match="unsupported gaze mode"):
        controller.dispatch_menu(MenuCommand("gaze_mode", "sometimes"))
    controller.shutdown()


def test_pet_without_gaze_frames_does_not_wait_for_cursor_stillness(qapp):
    controller, _, _, _, _ = _controller(qapp, catalog_factory=_dynamic_catalog)
    controller.start(startup=True)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    controller.autonomous_timer.stop()
    now = [1_000]
    controller._now_ms = lambda: now[0]
    controller._last_cursor_move_ms = now[0]
    controller._autonomous_not_before_ms = 0

    controller._schedule_autonomous()
    assert 16_000 <= controller._autonomous_not_before_ms <= 36_000
    now[0] = controller._autonomous_not_before_ms
    controller._last_cursor_move_ms = now[0]
    controller._autonomous_timeout()

    assert controller.current_action == "hello"
    controller.shutdown()


def test_non_default_form_suspends_gaze_and_restores_it_after_exit(
    qapp, tmp_path, monkeypatch
):
    controller, *_ = _multiform_controller(
        qapp,
        tmp_path,
        settings=replace(
            AppSettings(),
            pet_id="runtime-forms",
            gaze_enabled=True,
            gaze_mode="always",
            wander_enabled=False,
        ),
    )
    now = [0]
    controller._now_ms = lambda: now[0]
    cursor = QPoint(500, 300)

    class FixedCursor:
        @staticmethod
        def pos():
            return cursor

    monkeypatch.setattr(app_module, "QCursor", FixedCursor)
    try:
        controller.trigger_transformation("whiteFoxChange")
        now[0] = 200
        controller._advance_manual(now[0])
        controller._gaze_tick()
        controller._render_base(now[0])
        assert controller.settings.gaze_enabled
        assert controller.window.current_frame.identity[1] != "humanGaze"

        now[0] = 300
        controller._advance_manual(now[0])
        now[0] = 500
        controller._advance_manual(now[0])
        controller._gaze_tick()
        controller._render_base(now[0])
        assert controller.settings.gaze_enabled
        assert controller.window.current_frame.identity[1] == "humanGaze"
        assert len(controller.catalog.look_degrees) == 64
    finally:
        controller.shutdown()


def test_fixed_gaze_does_not_freeze_scripted_sequence(qapp, tmp_path):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("ritual")
        controller._fixed_look_degrees = 0.0

        now[0] = 100
        controller._animation_tick()

        assert controller.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
        assert controller.current_action == "spell"
        assert controller.timeline.started_ms == 100
        assert controller.window.current_frame.identity[1] == "spell"
    finally:
        controller.shutdown()


def test_fixed_gaze_does_not_render_default_form_gaze_in_gazeless_form(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("leaveAsFox")
        now[0] = 100
        controller._advance_manual(now[0])
        assert controller._current_form() == "whiteFox"
        controller._fixed_look_degrees = 0.0

        controller._animation_tick()

        assert controller.window.current_frame.identity[1] == "foxIdle"
    finally:
        controller.shutdown()


def test_look_menu_saves_fixed_gaze_without_overwriting_scripted_frame(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("ritual")
        controller._advance_manual(0)
        assert controller.window.current_frame.identity[1] == "spell"

        controller.dispatch_menu(MenuCommand("look", 0.0))

        assert controller._fixed_look_degrees == 0.0
        assert controller.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
        assert controller.window.current_frame.identity[1] == "spell"
        now[0] = 100
        controller._animation_tick()
        assert controller.timeline.started_ms == 100
    finally:
        controller.shutdown()


def test_look_menu_keeps_gazeless_form_base_instead_of_default_gaze(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("leaveAsFox")
        now[0] = 100
        controller._advance_manual(now[0])
        assert controller._current_form() == "whiteFox"
        assert controller.window.current_frame.identity[1] == "foxIdle"

        controller.dispatch_menu(MenuCommand("look", 0.0))

        assert controller._fixed_look_degrees == 0.0
        assert controller._current_form() == "whiteFox"
        assert controller.window.current_frame.identity[1] == "foxIdle"
    finally:
        controller.shutdown()

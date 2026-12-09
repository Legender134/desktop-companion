from dataclasses import replace

import pytest
from PySide6.QtCore import QRect

from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.settings import AppSettings

from multiform_app_support import _multiform_controller


def test_manual_transformation_runs_enter_resident_exit_and_restores_form(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        assert controller.multiform is not None
        assert controller.form_autoplay is not None

        controller.trigger_transformation("whiteFoxChange")
        assert controller.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
        assert controller.current_action == "changeEnter"

        now[0] = 200
        controller._advance_manual(now[0])
        assert controller._current_form() == "whiteFox"
        assert controller.current_action == "foxResident"
        assert controller.catalog.idle_action_for(controller._current_form()) == "foxIdle"
        assert controller.catalog.movement_actions_for(
            controller._current_form(), 1
        )[0].action_id == "foxRight"

        now[0] = 300
        controller._advance_manual(now[0])
        assert controller.current_action == "changeExit"

        now[0] = 500
        controller._advance_manual(now[0])
        assert controller._current_form() == "human"
        assert controller.current_action == "humanIdle"
        assert controller.behavior.mode is BehaviorMode.IDLE
    finally:
        controller.shutdown()


def test_menu_definitions_refresh_after_switching_to_single_form(qapp, tmp_path):
    controller, *_ = _multiform_controller(qapp, tmp_path)

    def labels(menu):
        result = []
        for action in menu.actions():
            result.append(action.text())
            if action.menu() is not None:
                result.extend(labels(action.menu()))
        return result

    try:
        controller.body_menu.aboutToShow.emit()
        multiform_labels = labels(controller.body_menu)
        assert "变身" in multiform_labels
        assert "White fox" in multiform_labels
        assert "Full human" in multiform_labels
        assert "Ritual" not in multiform_labels
        assert "Leave as fox" not in multiform_labels

        controller.dispatch_menu(MenuCommand("pet", "shiyi"))
        controller.body_menu.aboutToShow.emit()
        single_form_labels = labels(controller.body_menu)
        assert "变身" not in single_form_labels
        assert "Ritual" not in single_form_labels
        assert "动作展示" in single_form_labels
    finally:
        controller.shutdown()


def test_menu_commands_use_manual_runtime_apis_and_keep_kinds_distinct(
    qapp, tmp_path, monkeypatch
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    calls = []
    monkeypatch.setattr(
        controller,
        "trigger_transformation",
        lambda key, manual=True: calls.append(("transformation", key, manual)),
    )
    monkeypatch.setattr(
        controller,
        "trigger_sequence",
        lambda key, manual=True: calls.append(("sequence", key, manual)),
    )
    try:
        controller.dispatch_menu(MenuCommand("transformation", "shared"))
        controller.dispatch_menu(MenuCommand("sequence", "shared"))

        assert calls == [
            ("transformation", "shared", True),
            ("sequence", "shared", True),
        ]
    finally:
        controller.shutdown()


def test_restore_menu_exits_idle_non_default_form_without_teleporting(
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
        assert controller.multiform.busy is False

        controller.dispatch_menu(MenuCommand("restore_form"))

        assert controller.current_action == "changeExit"
        assert controller._current_form() == "whiteFox"
        now[0] = 300
        controller._advance_manual(now[0])
        assert controller._current_form() == "human"
    finally:
        controller.shutdown()


def test_sequence_repeats_complete_actions_then_holds_before_next_step(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("ritual")
        assert controller.current_action == "spell"

        now[0] = 100
        controller._advance_manual(now[0])
        assert controller.current_action == "spell"
        assert controller.timeline.started_ms == 100

        now[0] = 200
        controller._advance_manual(now[0])
        assert controller.current_action == "spell"
        assert controller._current_form() == "human"

        now[0] = 249
        controller._advance_manual(now[0])
        assert controller.current_action == "spell"
        now[0] = 250
        controller._advance_manual(now[0])
        assert controller.current_action == "finalPose"
        assert controller._current_form() == "whiteFox"

        now[0] = 350
        controller._advance_manual(now[0])
        assert controller.current_action == "finalPose"
        now[0] = 379
        controller._advance_manual(now[0])
        assert controller.current_action == "finalPose"
        now[0] = 380
        controller._advance_manual(now[0])
        assert controller._current_form() == "human"
        assert controller.current_action == "humanIdle"
    finally:
        controller.shutdown()


@pytest.mark.parametrize(
    ("animation_speed", "first_end_ms", "second_end_ms", "hold_end_ms"),
    (
        ("slow", 125, 250, 312),
        ("normal", 100, 200, 250),
        ("fast", 75, 150, 188),
    ),
)
def test_safe_stop_waits_for_speed_scaled_repeats_and_step_hold(
    qapp,
    tmp_path,
    animation_speed,
    first_end_ms,
    second_end_ms,
    hold_end_ms,
):
    controller, *_ = _multiform_controller(
        qapp,
        tmp_path,
        settings=replace(
            AppSettings(),
            pet_id="runtime-forms",
            animation_speed=animation_speed,
            gaze_enabled=False,
            wander_enabled=False,
        ),
    )
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("ritual")
        now[0] = first_end_ms - 1
        controller._advance_manual(now[0])
        assert controller._runtime_repeat_remaining == 2

        now[0] = first_end_ms
        controller._advance_manual(now[0])
        assert controller._runtime_repeat_remaining == 1
        controller.multiform.request_stop()

        now[0] = second_end_ms - 1
        controller._advance_manual(now[0])
        assert controller.current_action == "spell"

        now[0] = second_end_ms
        controller._advance_manual(now[0])
        assert controller.current_action == "spell"
        assert controller._runtime_hold_until_ms == hold_end_ms

        now[0] = hold_end_ms - 1
        controller._advance_manual(now[0])
        assert controller.current_action == "spell"

        now[0] = hold_end_ms
        controller._advance_manual(now[0])
        assert not controller.multiform.busy
        assert controller._current_form() == "human"
        assert controller.current_action == "humanIdle"
    finally:
        controller.shutdown()


@pytest.mark.parametrize(
    "phase",
    ("enter", "resident", "exit", "sequence-first", "sequence-second"),
)
@pytest.mark.parametrize("interrupt", ("drag", "pet-switch", "shutdown"))
def test_hard_cleanup_is_idempotent_at_every_runtime_boundary(
    qapp, tmp_path, phase, interrupt
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    if phase.startswith("sequence"):
        controller.trigger_sequence("ritual")
        controller._advance_manual(0)
        if phase == "sequence-second":
            now[0] = 100
            controller._advance_manual(now[0])
            now[0] = 200
            controller._advance_manual(now[0])
            now[0] = 250
            controller._advance_manual(now[0])
    else:
        controller.trigger_transformation("whiteFoxChange")
        controller._advance_manual(0)
        if phase in {"resident", "exit"}:
            now[0] = 200
            controller._advance_manual(now[0])
        if phase == "exit":
            now[0] = 300
            controller._advance_manual(now[0])

    runtime = controller.multiform
    assert runtime is not None and runtime.busy
    if interrupt == "drag":
        controller._begin_drag()
        assert controller.behavior.mode is BehaviorMode.DRAGGING
        assert not controller.autonomous_timer.isActive()
        assert not controller.wander_timer.isActive()
    elif interrupt == "pet-switch":
        controller._switch_pet("shiyi", force=True)
        assert controller.multiform is not runtime
        assert controller.multiform.current_form == controller.catalog.default_form
        assert not controller.form_autoplay.candidates
    else:
        controller.shutdown()
        assert not controller.animation_timer.isActive()
        assert not controller.gaze_timer.isActive()
        assert not controller.wander_timer.isActive()
        assert not controller.autonomous_timer.isActive()

    assert not runtime.busy
    assert runtime.current_form == "human"
    assert not runtime._sequence_steps
    frame = controller.window.current_frame
    assert frame.image.size() == frame.body_image.size()
    assert frame.body_rect == QRect(0, 0, frame.body_image.width(), frame.body_image.height())
    controller._hard_cancel_runtime()
    controller._hard_cancel_runtime()
    controller.shutdown()


def test_cleanup_strips_non_optional_effect_inside_body_bounds(qapp, tmp_path):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    try:
        layered_idle = controller.catalog.rendered_frames("humanIdle", "full")[0]
        assert layered_idle.image.size() == layered_idle.body_image.size()
        assert layered_idle.body_rect == QRect(
            0, 0, layered_idle.body_image.width(), layered_idle.body_image.height()
        )
        assert layered_idle.image != layered_idle.body_image

        controller.trigger_sequence("ritual")
        controller._hard_cancel_runtime()

        cleaned = controller.window.current_frame
        assert cleaned.image == cleaned.body_image
    finally:
        controller.shutdown()

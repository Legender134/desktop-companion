from dataclasses import replace

import pytest
from PySide6.QtCore import QPoint, QPointF

import shiyi_desktop_pet.app as app_module
from shiyi_desktop_pet.app import HoverSnapshot, restore_window_position
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect, Size
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings

from app_support import _StaticPetRegistry, _controller, _wide_effect_frames
from multiform_app_support import _multiform_controller, _multiform_definition


def test_first_launch_and_missing_screen_are_recoverable():
    screens = {"primary": Rect(0, 0, 1920, 1040)}
    selected, first = restore_window_position(
        AppSettings(), screens, "primary", Size(192, 208)
    )
    assert selected == "primary"
    assert first == Point(1696, 808)

    missing = replace(
        AppSettings(), screen_name="disconnected", relative_x=2.0, relative_y=-1.0
    )
    selected, restored = restore_window_position(
        missing, screens, "primary", Size(192, 208)
    )
    assert selected == "primary"
    assert 0 <= restored.x <= 1728 and 0 <= restored.y <= 832


def test_restore_uses_saved_monitor_center_ratios_and_negative_coordinates():
    screens = {
        "primary": Rect(0, 0, 1920, 1040),
        "left": Rect(-1280, -100, 1280, 984),
    }
    settings = replace(
        AppSettings(), screen_name="left", relative_x=0.25, relative_y=0.75
    )
    selected, restored = restore_window_position(
        settings, screens, "primary", Size(192, 208)
    )
    assert selected == "left"
    assert restored == Point(-1056, 534)


def test_restore_rejects_missing_screen_data():
    with pytest.raises(ValueError):
        restore_window_position(AppSettings(), {}, "primary", Size(192, 208))


def test_hover_snapshot_is_immutable_and_alpha_aware():
    snapshot = HoverSnapshot(
        alpha=bytes([0, 255, 0, 0]),
        width=2,
        height=2,
        bytes_per_line=2,
        scale=2.0,
        window_x=10,
        window_y=20,
        visible=True,
        cursor_x=12,
        cursor_y=20,
    )
    assert snapshot.hit_test()
    assert not replace(snapshot, cursor_x=10).hit_test()
    assert not replace(snapshot, visible=False).hit_test()
    assert not replace(snapshot, scale=0).hit_test()
    assert not replace(snapshot, cursor_x=100).hit_test()
    with pytest.raises(Exception):
        snapshot.visible = False


@pytest.mark.parametrize("scale", (1.25, 1.5))
@pytest.mark.parametrize("edge", ("left", "top"))
def test_hover_snapshot_rejects_fractional_points_before_scaled_body_edges(
    scale, edge
):
    snapshot = HoverSnapshot(
        alpha=bytes([255, 255, 255, 255]),
        width=2,
        height=2,
        bytes_per_line=2,
        scale=scale,
        window_x=10.0,
        window_y=20.0,
        visible=True,
        cursor_x=10.0,
        cursor_y=20.0,
    )
    outside = (
        replace(snapshot, cursor_x=snapshot.window_x - 0.25)
        if edge == "left"
        else replace(snapshot, cursor_y=snapshot.window_y - 0.25)
    )
    inside = (
        replace(snapshot, cursor_x=snapshot.window_x)
        if edge == "left"
        else replace(snapshot, cursor_y=snapshot.window_y)
    )

    assert not outside.hit_test()
    assert inside.hit_test()
    assert replace(
        snapshot,
        cursor_x=snapshot.window_x + snapshot.width * scale - 0.01,
        cursor_y=snapshot.window_y + snapshot.height * scale - 0.01,
    ).hit_test()
    assert not replace(
        snapshot, cursor_x=snapshot.window_x + snapshot.width * scale
    ).hit_test()
    assert not replace(
        snapshot, cursor_y=snapshot.window_y + snapshot.height * scale
    ).hit_test()


def test_rendered_gaze_half_step_rounds_to_the_same_shiyi_keyframe(qapp):
    controller, _, _, _, _ = _controller(qapp)
    try:
        rendered = controller._nearest_rendered_look_frame(33.75)
        expected = controller.catalog.look_frame_for(controller._current_form(), 45.0)

        assert rendered.identity == expected.identity
        assert rendered.body_image == expected.body_image
    finally:
        controller.shutdown()


@pytest.mark.parametrize("scale_percent", (100, 125, 150))
def test_wide_effect_movement_clamping_gaze_and_hover_use_body_geometry(
    qapp, monkeypatch, scale_percent
):
    controller, _, _, _, _ = _controller(
        qapp,
        settings=replace(
            AppSettings(),
            scale_percent=scale_percent,
            wander_enabled=False,
            gaze_mode="always",
        ),
    )
    try:
        original_rendered_frame = controller.catalog.rendered_frame
        wide_run_frames = _wide_effect_frames(
            controller.catalog.rendered_frames(ActionId.RUN_RIGHT)
        )
        monkeypatch.setattr(
            controller.catalog,
            "rendered_frame",
            lambda action, index, effects_quality="full": (
                wide_run_frames[index]
                if action == ActionId.RUN_RIGHT
                else original_rendered_frame(action, index, effects_quality)
            ),
        )
        area = controller._current_screen_area()
        pet = controller.window.pet_size()
        edge = QPointF(
            area.x + area.width - pet.width(),
            area.y + area.height - pet.height(),
        )
        controller.window.move_pet(edge)
        scale = scale_percent / 100.0
        current = controller.window.current_frame
        anchor_before = controller.window.mapToGlobal(
            QPoint(round(current.anchor.x() * scale), round(current.anchor.y() * scale))
        )

        controller.trigger_action(ActionId.RUN_RIGHT)
        controller.timeline.started_ms = 0
        controller._advance_manual(100)

        controller.window.show()
        body = controller.window.body_global_rect()
        current = controller.window.current_frame
        anchor_after = controller.window.mapToGlobal(
            QPoint(round(current.anchor.x() * scale), round(current.anchor.y() * scale))
        )
        assert anchor_after == anchor_before
        assert body.left() >= area.x
        assert body.top() >= area.y
        assert body.right() <= area.x + area.width
        assert body.bottom() <= area.y + area.height
        assert controller.window.width() == round(192 * 3 * scale)

        opaque = next(
            QPoint(x, y)
            for y in range(current.body_image.height())
            for x in range(current.body_image.width())
            if current.body_image.pixelColor(x, y).alpha() > 0
        )
        body_cursor = QPoint(
            round(body.x() + (opaque.x() + 0.5) * scale),
            round(body.y() + (opaque.y() + 0.5) * scale),
        )
        controller._refresh_hover_snapshot(body_cursor)
        assert controller.hover_snapshot.hit_test()
        effect_cursor = QPoint(
            round(
                body.x()
                - current.body_rect.width() * scale
                + (opaque.x() + 0.5) * scale
            ),
            body_cursor.y(),
        )
        controller._refresh_hover_snapshot(effect_cursor)
        assert not controller.hover_snapshot.hit_test()

        controller.behavior.manual_finished()
        gaze_cursor = QPoint(round(body.center().x() + 100), round(body.center().y()))
        captured = []

        class FixedCursor:
            @staticmethod
            def pos():
                return gaze_cursor

        monkeypatch.setattr(app_module, "QCursor", FixedCursor)
        monkeypatch.setattr(
            app_module,
            "cursor_angle",
            lambda dx, dy, dead_zone: captured.append((dx, dy, dead_zone)) or 0.0,
        )
        controller._gaze_tick()
        assert captured[0][0] == pytest.approx(gaze_cursor.x() - body.center().x())
        assert captured[0][1] == pytest.approx(gaze_cursor.y() - body.center().y())
    finally:
        controller.shutdown()


def test_gaze_uses_catalog_anchor_within_body_geometry(qapp, monkeypatch):
    controller, _, _, _, _ = _controller(
        qapp,
        settings=replace(
            AppSettings(),
            wander_enabled=False,
            gaze_mode="always",
        ),
    )
    try:
        controller.catalog.gaze_anchor_ratio = (0.25, 0.75)
        body = controller.window.body_global_rect()
        cursor = QPoint(round(body.right() + 100), round(body.bottom() + 100))
        captured = []

        class FixedCursor:
            @staticmethod
            def pos():
                return cursor

        monkeypatch.setattr(app_module, "QCursor", FixedCursor)
        monkeypatch.setattr(
            app_module,
            "cursor_angle",
            lambda dx, dy, dead_zone: captured.append((dx, dy, dead_zone)) or 0.0,
        )

        controller._gaze_tick()

        expected_x = body.left() + body.width() * 0.25
        expected_y = body.top() + body.height() * 0.75
        assert captured[0][0] == pytest.approx(cursor.x() - expected_x)
        assert captured[0][1] == pytest.approx(cursor.y() - expected_y)
    finally:
        controller.shutdown()


def test_effects_quality_switch_saves_redraws_same_timeline_frame_and_preserves_body(
    qapp, tmp_path
):
    controller, store, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_action("qualitySpell")
        now[0] = 150
        controller._render_current_frame()
        before = controller.window.current_frame
        assert before.identity[2:4] == ("full", 1)
        anchor_before = controller.window.mapToGlobal(before.anchor)
        body_before = controller.window.body_global_rect()
        controller._alpha_cache[("stale-quality",)] = (b"stale", 1)

        controller.dispatch_menu(MenuCommand("effects_quality", "simplified"))

        after = controller.window.current_frame
        assert controller.settings.effects_quality == "simplified"
        assert store.saved[-1].effects_quality == "simplified"
        assert after.identity[2:4] == ("simplified", 1)
        assert controller.window.mapToGlobal(after.anchor) == anchor_before
        assert controller.window.body_global_rect() == body_before
        assert ("stale-quality",) not in controller._alpha_cache
    finally:
        controller.shutdown()


def test_effects_quality_switch_is_safe_without_optional_layers(qapp):
    controller, store, *_ = _controller(qapp)
    try:
        controller.dispatch_menu(MenuCommand("effects_quality", "simplified"))

        assert controller.settings.effects_quality == "simplified"
        assert store.saved[-1].effects_quality == "simplified"
        assert controller.window.current_frame.identity[2] == "simplified"
    finally:
        controller.shutdown()


def test_effects_quality_switch_does_not_interrupt_wander_or_change_frame_index(
    qapp, tmp_path
):
    settings = replace(
        AppSettings(),
        pet_id="runtime-forms",
        wander_enabled=True,
        gaze_enabled=False,
    )
    controller, *_ = _multiform_controller(qapp, tmp_path, settings=settings)
    now = [150]
    controller._now_ms = lambda: now[0]
    target = Point(
        float(controller.window.x() + 100),
        float(controller.window.y()),
    )
    try:
        controller._wander_target = target
        controller._wander_direction = 1
        controller._wander_action = "qualitySpell"
        controller.timeline.start("qualitySpell", 0)
        controller._show_frame(
            controller.catalog.rendered_frames("qualitySpell", "full")[1]
        )

        controller.dispatch_menu(MenuCommand("effects_quality", "simplified"))

        assert controller._wander_target == target
        assert controller._wander_action == "qualitySpell"
        assert controller.window.current_frame.identity[1:4] == (
            "qualitySpell",
            "simplified",
            1,
        )
    finally:
        controller.shutdown()


def test_effects_quality_switch_redraws_fixed_gaze_with_selected_quality(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    try:
        controller.dispatch_menu(MenuCommand("look", 0.0))
        assert controller.window.current_frame.identity[1:4] == (
            "humanGaze",
            "full",
            0,
        )

        controller.dispatch_menu(MenuCommand("effects_quality", "simplified"))

        assert controller.window.current_frame.identity[1:4] == (
            "humanGaze",
            "simplified",
            0,
        )
    finally:
        controller.shutdown()


def test_effects_quality_public_menu_keeps_scripted_action_above_saved_fixed_look(
    qapp, tmp_path
):
    controller, *_ = _multiform_controller(qapp, tmp_path)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.trigger_sequence("ritual")
        assert controller.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
        controller._animation_tick()
        assert controller.window.current_frame.identity[1] == "spell"
        controller.dispatch_menu(MenuCommand("look", 0.0))
        assert controller._fixed_look_degrees == 0.0
        assert controller.window.current_frame.identity[1] == "spell"

        controller.dispatch_menu(MenuCommand("effects_quality", "simplified"))

        assert controller.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
        assert controller.window.current_frame.identity[1:4] == (
            "spell",
            "simplified",
            0,
        )
    finally:
        controller.shutdown()


def test_single_form_with_optional_layers_exposes_effects_quality_menu(qapp, tmp_path):
    definition = _multiform_definition(tmp_path)
    definition = replace(
        definition,
        forms=(definition.forms[0],),
        transformations=(),
        sequences=(),
        cooldown_groups=(),
    )
    single_form = PetRegistry(resource_root() / "pets", None).refresh().by_id("shiyi")
    assert single_form is not None
    controller, *_ = _controller(
        qapp,
        settings=replace(AppSettings(), pet_id=definition.pet_id),
        pet_registry=_StaticPetRegistry(definition, single_form),
        catalog_factory=None,
    )

    try:
        controller.body_menu.aboutToShow.emit()
        labels = [action.text() for action in controller.body_menu.actions()]
        assert "特效质量" in labels
        assert "变身" not in labels
    finally:
        controller.shutdown()

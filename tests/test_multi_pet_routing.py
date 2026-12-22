from dataclasses import replace
import json
from threading import Thread
from types import SimpleNamespace

import pytest
import shiboken6
from PySide6.QtCore import QCoreApplication, QEvent, QPoint, QPointF, QRect, Qt
from PySide6.QtGui import QColor, QImage, QPainter
from PySide6.QtWidgets import QAbstractButton, QSystemTrayIcon

from app_support import _controller, _install_test_pet
from shiyi_desktop_pet.hd_pack_service import PackFileChange
from shiyi_desktop_pet.keyboard_hook import LowLevelKeyboardHook, WM_KEYDOWN, WM_KEYUP
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import RenderedFrame
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.tray_controller import TrayController
from test_keyboard_hook import FakeKeyboardBackend


@pytest.fixture
def two_pets(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    backend = FakeKeyboardBackend()

    def make_hook(hit_test, *, enabled):
        return LowLevelKeyboardHook(hit_test, enabled=enabled, backend_factory=lambda: backend)

    app, store, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id="shiyi",
            sound_enabled=False,
            voice_enabled=False,
            gaze_enabled=False,
            autonomous_actions_enabled=False,
            auto_update_check_enabled=False,
        ),
        hook_factory=make_hook,
        tray_factory=TrayController,
    )
    try:
        app.start()
        primary = app.instance_router.primary_instance
        secondary = app.add_instance_for_testing("secondary", pet_id="shiyi")
        yield app, primary, secondary, backend, store
    finally:
        app.shutdown()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _place_pet(window, x, y, *, effect=False):
    image = QImage(90, 60, QImage.Format.Format_ARGB32_Premultiplied)
    body_rect = QRect(30, 0, 60, 60) if effect else image.rect()
    body = QImage(body_rect.size(), image.format())
    body_color = QColor(70, 130, 210)
    if effect:
        body.fill(0)
        painter = QPainter(body)
        painter.fillRect(30, 0, 30, 60, body_color)
        painter.end()
        image.fill(0)
        painter = QPainter(image)
        painter.fillRect(0, 0, 30, 60, QColor(200, 65, 170))
        painter.drawImage(body_rect.topLeft(), body)
        painter.end()
    else:
        body.fill(body_color)
        image = body
    frame = RenderedFrame(
        image, body, body_rect, QPoint(45, 60), ("input-fixture", effect),
    )
    window.set_frame(frame, 100, preserve_anchor=False)
    window.move(x, y)
    return window.mapToGlobal(QPoint(75, 30))


def _send_key(backend, message, digit):
    result = []
    worker = Thread(target=lambda: result.append(backend.callback(0, message, 0x30 + digit)))
    worker.start()
    worker.join(timeout=2)
    assert not worker.is_alive()
    return result[0]


def _click_button(qtbot, root, name):
    button = root.findChild(QAbstractButton, name)
    assert button is not None, name
    qtbot.mouseClick(button, Qt.MouseButton.LeftButton)


def test_overlap_routes_through_visual_effects_and_transparent_body_pixels(two_pets):
    app, lower, upper, backend, _ = two_pets
    _place_pet(lower.window, 100, 100)
    _place_pet(upper.window, 100, 100, effect=True)
    router = app.instance_router
    upper.window.raise_()

    upper_effect = upper.window.mapToGlobal(QPoint(15, 30))
    upper_transparent = upper.window.mapToGlobal(QPoint(45, 30))
    upper_body = upper.window.mapToGlobal(QPoint(75, 30))
    assert upper.window.current_frame.image.pixelColor(15, 30).alpha() > 0
    assert upper.window.current_frame.image.pixelColor(45, 30).alpha() == 0
    assert router.hit_test_global(QPointF(upper_effect)).instance_id == lower.instance_id
    assert router.hit_test_global(QPointF(upper_transparent)).instance_id == lower.instance_id
    assert router.hit_test_global(QPointF(upper_body)).instance_id == upper.instance_id

    app._refresh_hover_snapshot(upper_effect)
    assert _send_key(backend, WM_KEYDOWN, 4) == 1
    assert _send_key(backend, WM_KEYUP, 4) == 1
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert lower.current_action == "waving"
    assert upper.current_action == "idle"

    _place_pet(lower.window, 100, 100)
    upper.window.hide()
    assert router.hit_test_global(QPointF(upper_body)).instance_id == lower.instance_id
    upper.window.show()
    lower.window.raise_()
    assert router.hit_test_global(QPointF(upper_body)).instance_id == lower.instance_id


def test_right_click_commands_target_the_selected_window(two_pets, qtbot):
    app, primary, secondary, *_ = two_pets
    _place_pet(primary.window, 70, 100)
    secondary_body = _place_pet(secondary.window, 220, 100)

    qtbot.mouseClick(
        secondary.window, Qt.MouseButton.RightButton,
        pos=secondary.window.mapFromGlobal(secondary_body),
    )
    popup = app.ui.popover
    assert popup is not None and popup.isVisible()
    assert popup.state.instance_id == secondary.instance_id
    assert app.instance_router.focused_instance is secondary
    assert app.instance_router.primary_instance is primary
    assert app.window is primary.window
    assert app.catalog is primary.catalog

    _click_button(qtbot, popup, "act_waving")
    assert primary.current_action == "idle"
    assert secondary.current_action == "waving"
    from shiyi_desktop_pet.ui.widgets import ScaleControl

    popup.findChild(ScaleControl).spinbox.setValue(150)
    assert primary.window.scale_percent == app.settings.scale_percent == 100
    assert secondary.window.scale_percent == 150

    app.dispatch_menu(MenuCommand("action", "jumping", instance_id=primary.instance_id))
    assert primary.current_action == "jumping"
    assert secondary.current_action == "waving"


def test_digit_delivery_keeps_the_initial_target_and_drops_closed_lifetimes(two_pets):
    app, primary, secondary, backend, _ = two_pets
    primary_body = _place_pet(primary.window, 70, 100)
    secondary_body = _place_pet(secondary.window, 220, 100)

    app._refresh_hover_snapshot(primary_body)
    assert _send_key(backend, WM_KEYDOWN, 4) == 1
    assert primary.current_action == secondary.current_action == "idle"
    app._refresh_hover_snapshot(secondary_body)
    assert _send_key(backend, WM_KEYDOWN, 4) == 1
    assert _send_key(backend, WM_KEYUP, 4) == 1
    app.ui._set_focus(True)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert primary.current_action == "waving"
    assert secondary.current_action == "idle"
    app.ui._set_focus(False)

    app._refresh_hover_snapshot(secondary_body)
    assert _send_key(backend, WM_KEYDOWN, 5) == 1
    assert secondary.current_action == "idle"
    old_window = secondary.window
    app._close_pet_instance(secondary.instance_id)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(old_window)
    app.dispatch_menu(MenuCommand("action", "jumping", instance_id="secondary"))
    assert primary.current_action == "waving"
    reopened = app.add_instance_for_testing("secondary", pet_id="shiyi")
    app._refresh_hover_snapshot(primary_body)
    assert _send_key(backend, WM_KEYUP, 5) == 1
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert primary.current_action == "waving"
    assert reopened.current_action == "idle"

    reopened_body = _place_pet(reopened.window, 220, 100)
    app._refresh_hover_snapshot(reopened_body)
    assert _send_key(backend, WM_KEYDOWN, 5) == 1
    assert _send_key(backend, WM_KEYUP, 5) == 1
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert reopened.current_action == "jumping"
    assert primary.current_action == "waving"


def test_digit_snapshot_does_not_route_past_an_unavailable_foreground_pet(two_pets, monkeypatch):
    app, lower, upper, backend, _ = two_pets
    _place_pet(lower.window, 100, 100)
    body = _place_pet(upper.window, 100, 100)
    upper.window.raise_()
    eligible = upper.catalog.effective_digit_shortcuts
    monkeypatch.setattr(upper.catalog, "effective_digit_shortcuts", lambda form: {
        number: action for number, action in eligible(form).items() if number != 5
    })
    received = []
    monkeypatch.setattr(lower, "_digit_pressed", lambda digit: received.append(("lower", digit)))
    monkeypatch.setattr(upper, "_digit_pressed", lambda digit: received.append(("upper", digit)))
    passed = backend.call_next_result

    app._refresh_hover_snapshot(body)
    assert _send_key(backend, WM_KEYDOWN, 5) == passed
    assert _send_key(backend, WM_KEYUP, 5) == passed
    upper.behavior.begin_drag()
    app._refresh_hover_snapshot(body)
    assert _send_key(backend, WM_KEYDOWN, 4) == passed
    assert _send_key(backend, WM_KEYUP, 4) == passed
    upper.behavior.end_drag()

    app.ui._set_focus(True)
    app._refresh_hover_snapshot(body)
    assert _send_key(backend, WM_KEYDOWN, 4) == passed
    assert _send_key(backend, WM_KEYUP, 4) == passed
    app.ui._set_focus(False)
    app._refresh_hover_snapshot(body)
    assert _send_key(backend, WM_KEYDOWN, 4) == 1
    assert _send_key(backend, WM_KEYUP, 4) == 1
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert received == [("upper", 4)]


def test_digit_snapshot_tracks_visibility_and_pack_availability_without_pointer_motion(two_pets, monkeypatch):
    app, lower, upper, backend, _ = two_pets
    _place_pet(lower.window, 50, 100)
    point = _place_pet(upper.window, 260, 100)
    monkeypatch.setattr(app, "_cursor_position", lambda: point)
    app._publish_input_snapshot()

    def target():
        intent = app.hook._input_snapshot.routed_input.digit_intent(4)
        return intent.instance_id if intent is not None else None

    assert target() == upper.instance_id
    upper.window.hide()
    assert target() is None
    upper.window.show()
    assert target() == upper.instance_id
    change = PackFileChange(upper.catalog.manifest_path.parent.resolve())
    app._release_pack_media(change)
    try:
        assert target() is None
        assert _send_key(backend, WM_KEYDOWN, 4) == backend.call_next_result
    finally:
        app._restore_pack_changes({change})
    assert target() == upper.instance_id
    assert _send_key(backend, WM_KEYUP, 4) == backend.call_next_result


def test_digit_snapshot_rejects_changed_form_or_mapping_after_a_press(two_pets, monkeypatch):
    app, _, _, backend, _ = two_pets
    target = app.add_instance_for_testing("song", pet_id="songyu")
    body = _place_pet(target.window, 400, 100)
    target.window.raise_()
    app._settings = replace(app._settings, form_switch_mode="instant")
    generation = target.generation

    app._refresh_hover_snapshot(body)
    assert _send_key(backend, WM_KEYDOWN, 4) == 1
    assert _send_key(backend, WM_KEYUP, 4) == 1
    target._request_form("guzheng")
    assert (target.generation, target.stable_form_id) == (generation, "guzheng")
    after_switch = target.current_action
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert target.current_action == after_switch

    body = _place_pet(target.window, 400, 100)
    app._refresh_hover_snapshot(body)
    assert _send_key(backend, WM_KEYDOWN, 4) == 1
    assert _send_key(backend, WM_KEYUP, 4) == 1
    monkeypatch.setattr(target.catalog, "effective_digit_shortcuts", lambda _form: {4: "guzhengIdle"})
    received = []
    monkeypatch.setattr(target, "_digit_pressed", received.append)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.MetaCall)
    assert received == []


def test_input_snapshot_refreshes_when_form_changes_before_a_new_frame(two_pets, monkeypatch, qtbot):
    app, _, _, backend, _ = two_pets
    song = app.add_instance_for_testing("song", pet_id="songyu")
    body = _place_pet(song.window, 400, 100)
    frame = song.window.current_frame
    song.window.raise_()
    monkeypatch.setattr(app, "_cursor_position", lambda: body)
    app._publish_input_snapshot()
    assert app.hook._input_snapshot.routed_input.digit_intent(4).action == "blowTea"

    # Runtime form context changes before the new opening pose is presented.
    command = song.multiform.request_form(
        "guzheng", action=None, now_ms=song._now_ms(), hold_form=True, switch_mode="instant",
    )
    assert command is not None and song.stable_form_id == "guzheng"
    song._sync_voice_form()
    assert song.window.current_frame is frame
    snapshot = app.hook._input_snapshot.routed_input
    assert snapshot.digit_intent(2) is None
    assert snapshot.digit_intent(4).action == "guzhengPlay"

    assert _send_key(backend, WM_KEYDOWN, 2) == backend.call_next_result
    assert _send_key(backend, WM_KEYUP, 2) == backend.call_next_result
    qtbot.mouseDClick(song.window, Qt.MouseButton.LeftButton, pos=song.window.mapFromGlobal(body))
    assert song.stable_form_id == "guzheng"
    assert song.current_action == "guzhengPlay"


def test_closing_primary_preserves_tray_hub_settings_and_surviving_pet(two_pets, qtbot):
    app, primary, secondary, backend, store = two_pets
    window = primary.window
    tray = app.tray
    ui = app.ui
    for controller in (
        ui, tray, app.tuning, app._settings_save_timer, app.updater, app.feedback_client,
        app.pet_store, app.hd_packs, app.addon_packs, app.music_packs, app.wallpapers,
        app.storage_migration, primary, secondary,
    ):
        assert controller.parent() is app._host_root
    assert primary.window.parent() is secondary.window.parent() is None
    hub = ui.open_hub("behavior", instance_id=secondary.instance_id)
    assert hub.isVisible()

    window.close()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)

    assert not shiboken6.isValid(window)
    assert app.tray is tray and shiboken6.isValid(tray) and shiboken6.isValid(tray.menu)
    assert app.ui is ui and shiboken6.isValid(ui)
    assert ui.hub is hub and hub.isVisible()
    assert app.instance_router.primary_instance is secondary
    assert app.window is secondary.window
    assert app.window.isVisible() and app.hook.is_running
    assert backend.post_calls == 0

    hub.close()
    tray.menu.open_hub.trigger()
    assert ui.hub is not None and ui.hub.isVisible()
    assert ui.hub.state.instance_id == secondary.instance_id
    app.window.hide()
    tray._activated(QSystemTrayIcon.ActivationReason.DoubleClick)
    assert app.window.isVisible()

    app.dispatch_menu(MenuCommand("animation_speed", "fast"))
    qtbot.waitUntil(lambda: bool(store.saved) and store.saved[-1].animation_speed == "fast")
    app.dispatch_menu(MenuCommand("action", "waving"))
    assert secondary.current_action == "waving"

    last_window = secondary.window
    last_window.close()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert not shiboken6.isValid(last_window)
    assert app.instance_router.primary_instance is None and ui.hub is None
    assert _send_key(backend, WM_KEYDOWN, 4) == backend.call_next_result
    assert _send_key(backend, WM_KEYUP, 4) == backend.call_next_result

    reopened = app.add_instance_for_testing("secondary", pet_id="shiyi")
    assert app.window is reopened.window and app.window.isVisible()
    tray.menu.aboutToShow.emit()
    tray.menu.open_hub.trigger()
    assert ui.hub is not None and ui.hub.state.instance_id == reopened.instance_id


def test_refresh_restores_all_windows_when_secondary_staging_fails(two_pets, monkeypatch):
    app, primary, secondary, _, store = two_pets
    catalogs = (primary.catalog, secondary.catalog)
    frames = (primary.window.current_frame, secondary.window.current_frame)
    snapshot = app.pet_registry.snapshot
    saved = store.saved[:]
    show_frame = secondary.window.set_frame

    def fail_new_frame(frame, *args, **kwargs):
        if frame is not frames[1]:
            raise OSError("secondary window unavailable")
        return show_frame(frame, *args, **kwargs)

    monkeypatch.setattr(secondary.window, "set_frame", fail_new_frame)
    with pytest.raises(OSError, match="secondary window unavailable"):
        app._refresh_pets(notify=False)

    assert app.pet_registry.snapshot is snapshot
    assert store.saved == saved
    assert (primary.catalog, secondary.catalog) == catalogs
    assert (primary.window.current_frame, secondary.window.current_frame) == frames
    assert primary.animation_timer.isActive() and secondary.animation_timer.isActive()


@pytest.mark.parametrize("primary_uses_pack", [False, True], ids=["secondary-only", "both-pets"])
def test_live_pets_rebind_replaced_and_rolled_back_pack(two_pets, tmp_path, primary_uses_pack):
    app, primary, secondary, _, store = two_pets
    pet_id = "fixturepet"
    storage = tmp_path / "pack-storage"
    pack = _install_test_pet(storage / "pets", pet_id, "Initial name")
    assert app.switch_pack_storage(storage, migrate_existing=False)
    secondary._switch_pet(pet_id)
    assert secondary.effective_digit_shortcuts()[4] == "waving"
    app.dispatch_menu(MenuCommand("scale", "150", instance_id=secondary.instance_id))
    if primary_uses_pack:
        primary._switch_pet(pet_id)
    primary_catalog = primary.catalog
    assert secondary.window.scale_percent == 150

    backup = tmp_path / "backup"

    def publish(name):
        replacement = _install_test_pet(tmp_path / name, pet_id, name)
        manifest_path = replacement / "pet.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        manifest["digitShortcuts"]["4"] = {"Installed": "review", "Rejected": "waiting"}[name]
        manifest_path.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
        with app._voice_files.changing(pack, None):
            assert not secondary.animation_timer.isActive()
            assert primary.animation_timer.isActive() != primary_uses_pack
            pack.rename(backup)
            replacement.rename(pack)

    publish("Installed")
    app._reload_installed_pack(pet_id, "standard", is_update=True)
    backup.rename(tmp_path / "initial")
    assert secondary.catalog.display_name == "Installed"
    assert secondary.effective_digit_shortcuts()[4] == "review"
    assert secondary.animation_timer.isActive()
    assert (primary.catalog is primary_catalog) != primary_uses_pack
    if primary_uses_pack:
        assert primary.catalog.display_name == "Installed"
        assert primary.catalog is not secondary.catalog

    publish("Rejected")

    def fail_commit():
        assert secondary.catalog.display_name == "Rejected"
        assert secondary.effective_digit_shortcuts()[4] == "waiting"
        raise OSError("receipt unavailable")

    def rollback():
        pack.rename(tmp_path / "rejected-pack")
        backup.rename(pack)

    transaction = SimpleNamespace(directory=pack, commit=fail_commit, rollback=rollback)
    with pytest.raises(OSError, match="receipt unavailable"):
        app._verify_pack_install(app.pet_store, pet_id, "standard", transaction)

    assert secondary.catalog.display_name == "Installed"
    assert secondary.effective_digit_shortcuts()[4] == "review"
    assert secondary.animation_timer.isActive()
    assert secondary.window.scale_percent == 150
    assert primary.window.scale_percent == app.settings.scale_percent == store.saved[-1].scale_percent == 100
    assert not app._pack_media_blocked(secondary.catalog.manifest_path)
    if primary_uses_pack:
        assert primary.catalog.display_name == "Installed" and primary.animation_timer.isActive()
    else:
        assert primary.catalog is primary_catalog


def test_storage_switch_and_pack_refresh_after_last_pet_closes(two_pets, tmp_path):
    app, primary, secondary, _, store = two_pets
    app._close_pet_instance(secondary.instance_id)
    app._close_pet_instance(primary.instance_id)
    storage = tmp_path / "unused-storage"
    pack = _install_test_pet(storage / "pets", "fixturepet", "Installed without any windows")

    assert app.switch_pack_storage(storage, migrate_existing=False)
    assert app.active_storage_root() == storage
    assert store.saved[-1].pack_storage_dir == str(storage)
    committed = []
    transaction = SimpleNamespace(directory=pack, commit=lambda: committed.append(True))
    app._verify_pack_install(app.pet_store, "fixturepet", "standard", transaction)
    assert committed == [True]
    assert app.primary_instance is None
    assert app.pet_registry.snapshot.by_id("fixturepet").manifest_path.parent == pack


def test_storage_migration_rebinds_each_live_pack(two_pets, tmp_path, qtbot, monkeypatch):
    app, primary, secondary, _, store = two_pets
    source = tmp_path / "pack-source"
    target = tmp_path / "pack-destination"
    _install_test_pet(source / "pets", "firstpet", "First pet")
    _install_test_pet(source / "pets", "secondpet", "Second pet")
    assert app.switch_pack_storage(source, migrate_existing=False)
    primary._switch_pet("firstpet")
    secondary._switch_pet("secondpet")
    app.dispatch_menu(MenuCommand("scale", 125, instance_id=secondary.instance_id))
    old_catalogs = (primary.catalog, secondary.catalog)

    def fail_save(*args, **kwargs):
        raise OSError("settings unavailable")

    with monkeypatch.context() as patch:
        patch.setattr(app, "_save_settings", fail_save)
        with qtbot.waitSignal(app.storage_migration.migrationCompleted, timeout=6000) as failure:
            assert app.switch_pack_storage(tmp_path / "failed-destination", migrate_existing=True)

    assert failure.args[0] is False
    assert "settings unavailable" in failure.args[1]
    assert (primary.catalog, secondary.catalog) == old_catalogs
    assert primary.animation_timer.isActive() and secondary.animation_timer.isActive()
    assert app.active_storage_root() == source
    assert store.saved[-1].pack_storage_dir == str(source)

    with qtbot.waitSignal(app.storage_migration.migrationCompleted, timeout=6000) as result:
        assert app.switch_pack_storage(target, migrate_existing=True)

    assert result.args[0] is True
    assert store.saved[-1].pack_storage_dir == str(target)
    assert primary.catalog.manifest_path.parent == target / "pets" / "firstpet"
    assert secondary.catalog.manifest_path.parent == target / "pets" / "secondpet"
    assert primary.animation_timer.isActive() and secondary.animation_timer.isActive()
    assert secondary.window.scale_percent == 125
    assert not (source / "pets" / "firstpet").exists()
    assert not (source / "pets" / "secondpet").exists()

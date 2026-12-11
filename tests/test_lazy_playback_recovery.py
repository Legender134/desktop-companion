"""Exercise runtime recovery from lazy reads of real damaged WebP assets."""

from copy import deepcopy
import json
from pathlib import Path
from unittest.mock import Mock

import pytest
from PySide6.QtGui import QImageReader

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore
from shiyi_desktop_pet import _animation_atlas as atlas_runtime
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.settings import AppSettings
from test_lazy_atlas import _small_pack


def _install_pack(root: Path, pet_id: str, *, idle_in_secondary: bool = False) -> Path:
    temporary = _small_pack(root, ("character", "secondary"))
    manifest_path = temporary / "pet.json"
    manifest = json.loads(manifest_path.read_text("utf-8"))
    manifest.update(id=pet_id, displayName=pet_id)
    manifest["forms"]["default"]["interactionActions"].append("secondaryOne")
    if idle_in_secondary:
        manifest["actions"]["rest"]["layers"][0]["atlas"] = "secondary"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    pack = root / pet_id
    temporary.rename(pack)
    return pack


def _corrupt_payload(path: Path) -> bytes:
    original = path.read_bytes()
    assert original[12:16] == b"VP8L"
    path.write_bytes(original[:25] + bytes(len(original) - 25))
    assert QImageReader(str(path), b"webp").size().width() == 8
    return original


def _controller(qapp, registry, pet_id, **settings):
    store = MemorySettingsStore(AppSettings(
        pet_id=pet_id, gaze_enabled=False, wander_enabled=False, **settings,
    ))
    audio = Mock(spec=ActionAudioPlayer)
    app = DesktopPetApplication(
        qapp, settings_store=store, startup_manager=FakeStartup(),
        pet_registry=registry, hook_factory=FakeHook, tray_factory=FakeTray,
        audio_player=audio,
    )
    return app, store, audio


@pytest.mark.parametrize("damage_default", (False, True))
def test_startup_falls_back_after_selected_idle_payload_failure(qapp, tmp_path, damage_default):
    preferred = _install_pack(tmp_path, "preferred", idle_in_secondary=True)
    default = _install_pack(tmp_path, "shiyi", idle_in_secondary=True)
    _install_pack(tmp_path, "another")
    _corrupt_payload(preferred / "secondary.webp")
    if damage_default:
        _corrupt_payload(default / "secondary.webp")
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    assert len(registry.refresh().pets) == 3

    app, store, _ = _controller(qapp, registry, "preferred")
    try:
        assert app.catalog.pet_id == ("another" if damage_default else "shiyi")
        assert app.current_action == "rest"
        assert "preferred" not in dict(app.pet_choices)
        assert registry.snapshot.issues[0].pet_directory == preferred
        assert "secondary" in registry.snapshot.issues[0].message
        assert not registry.snapshot.unavailable_pet_ids
        assert store.saved[-1].pet_id == app.catalog.pet_id
    finally:
        app.shutdown()


def test_startup_preserves_preferred_pet_on_late_permission_error(qapp, tmp_path, monkeypatch):
    preferred = _install_pack(tmp_path, "preferred", idle_in_secondary=True)
    _install_pack(tmp_path, "shiyi")
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    decode = atlas_runtime._decode_atlas_image

    def unavailable(atlas, dimensions):
        if atlas.path == preferred / "secondary.webp":
            raise PermissionError("temporarily unavailable")
        return decode(atlas, dimensions)

    with monkeypatch.context() as patch:
        patch.setattr(atlas_runtime, "_decode_atlas_image", unavailable)
        app, store, _ = _controller(qapp, registry, "preferred")
    try:
        assert app.catalog.pet_id == "shiyi"
        assert not store.saved
        assert registry.snapshot.unavailable_pet_ids == {"preferred"}
        app.dispatch_menu(MenuCommand("refresh_pets"))
        assert app.catalog.pet_id == "preferred"
        assert store.saved[-1].pet_id == "preferred"
    finally:
        app.shutdown()


@pytest.mark.parametrize("recovery", ("refresh", "switch"))
def test_manual_playback_returns_to_idle_once_then_can_resume(qapp, qtbot, tmp_path, monkeypatch, recovery):
    preferred = _install_pack(tmp_path, "preferred")
    _install_pack(tmp_path, "shiyi")
    asset = preferred / "secondary.webp"
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    app, _, audio = _controller(qapp, registry, "preferred")
    try:
        app.start()
        original_idle = app.window.current_frame
        original_asset = _corrupt_payload(asset)
        decode = atlas_runtime._decode_atlas_image
        reads = []

        def record(atlas, dimensions):
            if atlas.path == asset:
                reads.append(atlas.key)
            return decode(atlas, dimensions)

        monkeypatch.setattr(atlas_runtime, "_decode_atlas_image", record)
        app.window.action_requested.emit("secondaryOne")
        qtbot.waitUntil(lambda: app.current_action == "rest")

        assert app.current_action == "rest"
        assert app.timeline.action == "rest"
        assert app.window.current_frame is original_idle
        assert "secondary" in app.tray.messages[-1][1]
        assert audio.stop.called
        assert not any(timer.isActive() for timer in (
            app.animation_timer, app.gaze_timer, app.wander_timer, app.autonomous_timer,
        ))
        expected_messages = list(app.tray.messages)
        app.animation_timer.timeout.emit()
        app.gaze_timer.timeout.emit()
        app.autonomous_timer.timeout.emit()
        assert app.tray.messages == expected_messages
        assert reads == ["secondary"]

        if recovery == "refresh":
            asset.write_bytes(original_asset)
            app.dispatch_menu(MenuCommand("refresh_pets"))
            assert app.catalog.pet_id == "preferred"
            app.window.action_requested.emit("secondaryOne")
            expected = app.catalog.frame_request_key("secondaryOne", 0)
            qtbot.waitUntil(lambda: app.window.current_frame.identity == expected)
            assert app.current_action == "secondaryOne"
        else:
            app.ui.run(MenuCommand("pet", "shiyi"))
            assert app.catalog.pet_id == "shiyi"
        assert app.animation_timer.isActive()
    finally:
        app.shutdown()


def test_damaged_candidate_does_not_pause_live_pet(qapp, qtbot, tmp_path):
    preferred = _install_pack(tmp_path, "preferred")
    _install_pack(tmp_path, "candidate", idle_in_secondary=True)
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    app, store, audio = _controller(qapp, registry, "preferred")
    try:
        app.start()
        app.trigger_action("hello")
        qtbot.waitUntil(lambda: app.timeline.action == "hello")
        active_timeline = (app.timeline.action, app.timeline.started_ms)
        _corrupt_payload(tmp_path / "candidate" / "secondary.webp")
        audio.reset_mock()
        with pytest.raises(ValueError, match="atlas secondary"):
            app.dispatch_menu(MenuCommand("pet", "candidate"))
        assert app.catalog.pet_id == "preferred"
        assert (app.timeline.action, app.timeline.started_ms) == active_timeline
        assert app.animation_timer.isActive()
        assert not audio.mock_calls
        assert not store.saved
        assert preferred.name == app.catalog.pet_id
    finally:
        app.shutdown()


@pytest.mark.parametrize("mode", ("transition", "instant"))
def test_failed_form_change_lands_back_on_safe_idle(qapp, tmp_path, mode):
    preferred = _install_pack(tmp_path, "preferred")
    manifest_path = preferred / "pet.json"
    manifest = json.loads(manifest_path.read_text("utf-8"))
    default = manifest["forms"]["default"]
    default["interactionActions"].remove("secondaryOne")
    manifest["forms"]["alternate"] = {
        **default, "idleAction": "altIdle", "representativeAction": "altIdle",
    }
    manifest["actions"]["altIdle"] = deepcopy(manifest["actions"]["rest"])
    if mode == "instant":
        manifest["actions"]["altIdle"]["layers"][0]["atlas"] = "secondary"
    manifest["formRotation"] = {"mode": "peerUniform"}
    manifest["formTransitionEffect"] = {"action": "secondaryOne", "swapFrame": 0}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    _corrupt_payload(preferred / "secondary.webp")
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    app, _, audio = _controller(
        qapp, registry, "preferred", form_switch_mode=mode, auto_form_switch_enabled=False,
    )
    try:
        app.start()
        original_idle = app.window.current_frame
        app.dispatch_menu(MenuCommand("form", "alternate"))
        assert app._current_form() == "default"
        assert not app.multiform.busy
        assert app.current_action == "rest"
        assert app.window.current_frame is original_idle
        assert "secondary" in app.tray.messages[-1][1]
        assert audio.stop.called
    finally:
        app.shutdown()

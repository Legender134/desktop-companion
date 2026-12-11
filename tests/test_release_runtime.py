"""Exercise the shipped packs through the application's Qt menu and timer callbacks."""

import gc
import json
import shutil
import time
from dataclasses import replace
from random import Random
from unittest.mock import Mock
from weakref import ref

import pytest
from PySide6.QtCore import QCoreApplication, QPoint

from shiyi_desktop_pet import _animation_atlas
from shiyi_desktop_pet import app as app_module
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore


class Clock:
    now = 0

    def finish_clip(self, app):
        action = app.timeline.action
        spec = app.catalog.spec(action)
        duration = spec.cycle_ms * (spec.loops or 1) + spec.hold_ms
        self.now = app.timeline.started_ms + duration - 1
        app._animation_tick()
        assert app.timeline.action == action
        self.now += 1
        app._animation_tick()
        deadline = time.monotonic() + 2.0
        while (pet := app.primary_instance) is not None and pet._pending_playback is not None:
            if time.monotonic() >= deadline:
                break
            QCoreApplication.processEvents()
            time.sleep(0.005)


@pytest.fixture
def desktop(qapp, tmp_path, monkeypatch):
    clock = Clock()
    apps = []
    monkeypatch.setattr(DesktopPetApplication, "_now_ms", lambda self: clock.now)
    monkeypatch.setattr(app_module.QCursor, "pos", staticmethod(lambda: QPoint(700, 160)))
    monkeypatch.setenv("APPDATA", str(tmp_path))

    def open_pet(pet_id="songyu", *, loader=None, registry=None, **preferences):
        settings = replace(AppSettings(), pet_id=pet_id, **preferences)
        if loader is None:
            dependencies = {"pet_registry": registry or PetRegistry(resource_root() / "pets", tmp_path / "pets")}
        else:
            dependencies = {"catalog_loader": loader}
        app = DesktopPetApplication(
            qapp, settings_store=MemorySettingsStore(settings), startup_manager=FakeStartup(),
            hook_factory=FakeHook, tray_factory=FakeTray, random=Random(4), **dependencies,
        )
        apps.append(app)
        app.start(startup=True)
        return app, clock

    yield open_pet
    for app in apps:
        app.shutdown()


@pytest.mark.parametrize(("sequence", "clips"), [
    ("flightSortie", ["takeoffRight", "flightCruiseRight", "flightCruiseRight", "landRight"]),
    ("bellFlightSortie", ["summonBell", "bellTakeoffRight", "bellFlightCruiseRight",
                          "bellFlightCruiseRight", "bellLandRight", "dismissBell"]),
])
def test_songyu_sortie_plays_every_clip_then_returns_to_idle(desktop, sequence, clips):
    app, clock = desktop()
    app.dispatch_menu(MenuCommand("sequence", sequence))
    for clip in clips:
        assert app.timeline.action == clip
        assert app.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
        clock.finish_clip(app)
    assert (app.timeline.action, app.multiform.current_form) == ("idle", "default")
    assert app.behavior.mode is BehaviorMode.IDLE and not app.multiform.busy
    for move in ("moveRight", "bellMoveRight"):
        assert app.catalog.spec(move).loops is None


def test_older_songyu_manifest_finishes_looping_steps_and_form_representative(desktop, tmp_path):
    bundled = tmp_path / "old-packs"
    copy = shutil.copytree(resource_root() / "pets/songyu", bundled / "songyu")
    manifest = copy / "pet.json"
    data = json.loads(manifest.read_text(encoding="utf-8"))
    data["sequences"]["flightSortie"]["steps"][1]["action"] = "moveRight"
    data["forms"]["bell"]["representativeAction"] = "bellIdle"
    manifest.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    app, clock = desktop(registry=PetRegistry(bundled, None), auto_form_switch_enabled=False)

    app.dispatch_menu(MenuCommand("sequence", "flightSortie"))
    for action in ("takeoffRight", "moveRight", "moveRight", "landRight"):
        assert app.timeline.action == action
        clock.finish_clip(app)
    assert app.timeline.action == "idle" and not app.multiform.busy
    app.dispatch_menu(MenuCommand("transformation", "enterBell"))
    clock.finish_clip(app)
    app.dispatch_menu(MenuCommand("transformation", "enterBell"))
    assert app.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE and app.timeline.action == "bellIdle"
    clock.finish_clip(app)
    assert app.behavior.mode is BehaviorMode.IDLE and app.multiform.current_form == "bell"
    assert app.catalog.spec("bellIdle").loops is None


def test_on_disk_pack_damaged_after_scan_cannot_interrupt_old_pet(desktop, qtbot, tmp_path):
    user = tmp_path / "user-packs"
    copy = shutil.copytree(resource_root() / "pets/songyu", user / "customflight")
    manifest_path = copy / "pet.json"
    data = json.loads(manifest_path.read_text(encoding="utf-8"))
    data["id"] = "customflight"
    manifest_path.write_text(json.dumps(data, ensure_ascii=False), encoding="utf-8")
    registry = PetRegistry(resource_root() / "pets", user, validator=AnimationCatalog.load_definition)
    app, _ = desktop("shiyi", registry=registry)
    assert registry.snapshot.by_id("customflight") is not None
    action = app.catalog.action_ids[4]
    app.dispatch_menu(MenuCommand("action", action))
    qtbot.waitUntil(lambda: app.timeline.action == action)
    old_catalog, old_frame, old_action = app.catalog, app.window.current_frame, app.timeline.action
    saved = list(app.settings_store.saved)
    (copy / "spritesheet.webp").write_bytes(b"damaged test copy")
    with pytest.raises(ValueError, match="decode"):
        app.dispatch_menu(MenuCommand("pet", "customflight"))
    assert app.catalog is old_catalog and app.window.current_frame is old_frame
    assert app.timeline.action == old_action and app.behavior.mode is BehaviorMode.MANUAL_ACTION
    assert app.settings.pet_id == "shiyi" and app.settings_store.saved == saved


def test_nangongwan_eight_second_gaze_timeout_respects_long_action_and_audio(desktop, monkeypatch, qtbot):
    app, clock = desktop("nangongwan")

    def unexpected_batch(*args):
        pytest.fail("playback requested the entire action")

    monkeypatch.setattr(app.catalog, "rendered_frames", unexpected_batch)
    clock.now = 100
    app._gaze_tick()
    assert app.behavior.mode is BehaviorMode.GAZE
    app.dispatch_menu(MenuCommand("action", "completeShowcase"))
    qtbot.waitUntil(lambda: app.timeline.action == "completeShowcase")
    started = app.timeline.started_ms
    stop = Mock(wraps=app._audio_player.stop)
    monkeypatch.setattr(app._audio_player, "stop", stop)
    clock.now = 8_500
    app._gaze_tick()
    assert app.behavior.gaze_degrees is None
    assert app.behavior.mode is BehaviorMode.MANUAL_ACTION
    assert (app.timeline.action, app.timeline.started_ms) == ("completeShowcase", started)
    stop.assert_not_called()
    app._animation_tick()
    index = app.catalog.spec("completeShowcase").frame_index_at(clock.now - started)
    expected = app.catalog.frame_request_key("completeShowcase", index)
    qtbot.waitUntil(lambda: app.window.current_frame.identity == expected)


def test_restore_at_songyu_safe_stop_rearms_wander_and_autoplay(desktop, qtbot):
    app, clock = desktop(wander_enabled=True)
    assert app.wander_timer.isActive() and app.autonomous_timer.isActive()
    app.dispatch_menu(MenuCommand("sequence", "dunguangDash"))
    app.dispatch_menu(MenuCommand("restore_form"))
    assert not app.autonomous_timer.isActive() and not app.wander_timer.isActive()
    assert app.timeline.action == "burstRight"
    clock.finish_clip(app)
    qtbot.waitUntil(lambda: app.behavior.mode is BehaviorMode.WANDER)
    assert not app.multiform.busy
    assert app.wander_timer.isActive() and app.autonomous_timer.isActive()
    app.shutdown()
    assert not any(timer.isActive() for timer in (
        app.wander_timer, app.autonomous_timer, app.animation_timer, app.gaze_timer,
    ))


def test_held_songyu_form_consumes_pending_request_and_reselection_finishes(desktop):
    app, clock = desktop(auto_form_switch_enabled=False)
    app.dispatch_menu(MenuCommand("transformation", "enterBell"))
    app.dispatch_menu(MenuCommand("transformation", "enterGuzheng"))
    for action in ("summonBell", "dismissBell", "summonGuzheng"):
        assert app.timeline.action == action
        clock.finish_clip(app)
    assert not app.multiform.busy and app.multiform._pending is None
    assert app.timeline.action == "guzhengIdle"
    app.dispatch_menu(MenuCommand("transformation", "enterGuzheng"))
    assert app.timeline.action == "guzhengPlay"
    clock.finish_clip(app)
    assert app.behavior.mode is BehaviorMode.IDLE and app.timeline.action == "guzhengIdle"


def test_airborne_nondefault_form_defers_each_expired_bucket(desktop):
    app, clock = desktop(wander_enabled=True, auto_form_switch_enabled=False)
    app.dispatch_menu(MenuCommand("transformation", "enterBell"))
    clock.finish_clip(app)
    app.dispatch_menu(MenuCommand("toggle", True, "auto_form_switch_enabled"))
    clock.now = app.form_autoplay.next_deadline_ms()
    app.begin_wander()
    assert app.wander_target is not None and app._wander_phase == "takeoff"
    for _ in range(3):
        app._autonomous_timeout()
        assert app.form_autoplay.next_deadline_ms() == clock.now + app.form_autoplay.DEFER_DELAY_MS
        assert app.autonomous_timer.interval() == app.form_autoplay.DEFER_DELAY_MS
        assert app.multiform.current_form == "bell" and not app.multiform.busy
        clock.now += app.autonomous_timer.interval()


def test_real_four_pet_scan_decodes_only_icons_and_retains_only_selected(desktop, source_pet_ids, monkeypatch):
    decoded = []
    atlas_reads = []
    scan_reads = []
    expected_atlases = []
    for pet_id in source_pet_ids:
        manifest = json.loads(
            (resource_root() / "pets" / pet_id / "pet.json").read_text(encoding="utf-8")
        )
        icon = manifest.get("iconFrame", {}).get("atlas", next(iter(manifest["atlases"])))
        expected_atlases.append((pet_id, manifest["atlases"][icon]["path"]))
    decode = _animation_atlas._decode_atlas_image

    def read_atlas(atlas, dimensions):
        atlas_reads.append((atlas.path.parent.name, atlas.path.name))
        return decode(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", read_atlas)

    def load(definition):
        start = len(atlas_reads)
        catalog = AnimationCatalog.load_definition(definition)
        scan_reads.extend(atlas_reads[start:])
        decoded.append((definition.pet_id, ref(catalog)))
        return catalog

    app, _ = desktop(loader=load)
    idle_layer = app.catalog.definition(app.catalog.idle_action).layers[0]
    idle_sheet = app.catalog._atlas_definitions[idle_layer.atlas_id].path.name
    for round_number in (1, 2):
        if round_number == 2:
            app.dispatch_menu(MenuCommand("refresh_pets"))
        assert sorted(pet_id for pet_id, _ in decoded[-4:]) == source_pet_ids
        assert len(decoded) == 4 * round_number
        assert sorted(scan_reads) == sorted(expected_atlases * round_number)
        # Songyu precedes Ziling in the scan. Its raw icon sheet is released
        # while Ziling is inspected, then reopened to display Songyu's idle.
        expected_reads = expected_atlases + [("songyu", idle_sheet)]
        assert sorted(atlas_reads) == sorted(expected_reads * round_number)
        gc.collect()
        assert [pet_id for pet_id, catalog in decoded if catalog() is not None] == ["songyu"]
        assert next(catalog() for _, catalog in decoded if catalog() is not None) is app.catalog


def test_nangongwan_long_showcase_bounds_body_alpha_and_keeps_snapshot(desktop):
    app, _ = desktop("nangongwan")
    frames = app.catalog.rendered_frames("completeShowcase")
    assert len(frames) == 448
    app._show_frame(frames[0])
    app._refresh_hover_snapshot()
    first = app.hover_snapshot
    first_hit = first.hit_test()
    for frame in frames:
        app._show_frame(frame)
        app._refresh_hover_snapshot()
    cache = app._alpha_cache
    assert len(cache) <= cache.max_entries < len(frames)
    assert cache.byte_count <= cache.max_bytes <= 48 * 1024 * 1024
    assert frames[0].identity not in cache
    assert first.alpha == b"" and cache.byte_count == 0 and first.hit_test() == first_hit


def test_menu_body_dimensions_follow_real_switch_and_window_rounding(desktop):
    app, _ = desktop()
    for pet_id, base, scaled in (("songyu", "296×382", "222×286"), ("shiyi", "192×208", "144×156")):
        app.dispatch_menu(MenuCommand("pet", pet_id))
        size = next(item for item in app.menu_controller.items if item.label == "大小")
        assert f"100%={base}" in size.description and f"75%={scaled}" in size.description
        assert scaled in next(item.description for item in size.children if item.label == "75%")


@pytest.mark.parametrize(("wander", "interactions"), [(False, False), (True, False), (False, True)])
def test_form_switch_runs_independently_of_other_activity_toggles(desktop, wander, interactions):
    app, clock = desktop(wander_enabled=wander, autonomous_actions_enabled=interactions)
    clock.now = app.form_autoplay.next_deadline_ms()
    app._autonomous_timeout()
    assert app.multiform.busy and app.timeline.action in {"summonBell", "summonGuzheng"}


def test_disabled_form_switch_allows_normal_autonomous_actions(desktop):
    app, clock = desktop(auto_form_switch_enabled=False)
    clock.now = max(app.form_autoplay.next_deadline_ms(), app._autonomous_not_before_ms)
    app._autonomous_timeout()
    assert not app.multiform.busy and app.multiform.current_form == "default"
    assert app.behavior.mode is BehaviorMode.MANUAL_ACTION


def test_turning_switch_off_during_residence_holds_the_manual_form(desktop):
    app, clock = desktop(autonomous_actions_enabled=False)
    app.dispatch_menu(MenuCommand("transformation", "enterBell"))
    clock.finish_clip(app)
    assert app.timeline.action == "bellWave"
    app.dispatch_menu(MenuCommand("toggle", False, "auto_form_switch_enabled"))
    clock.finish_clip(app)
    clock.now += 600_000
    app._autonomous_timeout()
    assert app.multiform.current_form == "bell" and not app.multiform.busy
    assert not app.autonomous_timer.isActive()


def test_reenabling_form_switch_restores_held_form_and_reschedules(desktop, tmp_path):
    app, clock = desktop(auto_form_switch_enabled=False, autonomous_actions_enabled=False)
    app.dispatch_menu(MenuCommand("transformation", "enterBell"))
    clock.finish_clip(app)
    assert app.timeline.action == "bellIdle"
    store = SettingsStore(tmp_path / "pet.ini")
    store.save(app.settings)
    assert store.load().auto_form_switch_enabled is False
    app.dispatch_menu(MenuCommand("toggle", True, "auto_form_switch_enabled"))
    clock.now = max(clock.now, app.form_autoplay.next_deadline_ms())
    app._autonomous_timeout()
    assert app.timeline.action == "dismissBell"
    clock.finish_clip(app)
    assert app.multiform.current_form == "default" and not app.multiform.busy
    assert app.autonomous_timer.isActive()
    store.save(app.settings)
    assert store.load().auto_form_switch_enabled is True

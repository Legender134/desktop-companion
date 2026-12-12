import configparser
from dataclasses import replace
import hashlib
from io import BytesIO
import json
from pathlib import Path
from random import Random
import re
import shutil
from threading import Event
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from PySide6.QtCore import QBuffer, QCoreApplication, QEvent, QIODevice, QPoint, Qt, QTimer
from PySide6.QtGui import QColor, QImage
from PySide6.QtWidgets import QAbstractButton, QMessageBox

from app_support import FakeHook, FakeStartup, FakeTray, _install_test_pet
from shiyi_desktop_pet import _pack_archive_io, modular_pack_service, storage_service
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.hd_pack_service import PackInstallTransaction, read_installed_pack_sha256
from shiyi_desktop_pet.instance_pack_reload import commit_reload, prepare_reload, rollback_reload
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_instance import PetInstance
from shiyi_desktop_pet.pet_registry import PetRegistry, PetRegistrySnapshot
from shiyi_desktop_pet.pet_store_service import CloudPackVariant, download_and_install_store_pack
from shiyi_desktop_pet.product import SETTINGS_DIRECTORY
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, InstanceSettings, PetOverrides, SettingsStore
from shiyi_desktop_pet.windows_wallpaper import WallpaperSnapshot


SECOND = "p_a2"
THIRD = "p_a3"


@pytest.fixture
def desktop(qapp, tmp_path, monkeypatch):
    roaming = tmp_path / "roaming"
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    default_storage = roaming / SETTINGS_DIRECTORY
    bundled = tmp_path / "bundled"
    _install_test_pet(bundled, "shiyi", "Shiyi")
    store = SettingsStore(tmp_path / "settings.ini")
    apps = []

    def start(settings=None, *, storage=None, wallpaper_backend=None):
        if settings is not None:
            store.save(replace(
                settings,
                gaze_enabled=False,
                wander_enabled=False,
                autonomous_actions_enabled=False,
                auto_form_switch_enabled=False,
                sound_enabled=False,
                voice_enabled=False,
            ))
        root = default_storage if storage is None else storage
        preferences = store.load(defer_pet_validation=True)
        app = None
        registry = PetRegistry(
            bundled, root / "pets", validator=AnimationCatalog.load_definition,
            hd_root=root / "hd-packs", uhd_root=root / "uhd-packs", addon_root=root / "addon-packs",
            hd_enabled_supplier=lambda: (app.settings if app is not None else preferences).hd_pack_pets,
            uhd_enabled_supplier=lambda: (app.settings if app is not None else preferences).uhd_pack_pets,
        )
        app = DesktopPetApplication(
            qapp, settings_store=store, startup_manager=FakeStartup(), hook_factory=FakeHook,
            tray_factory=FakeTray, random=Random(0), pet_registry=registry, auto_check_updates=False,
            wallpaper_backend=wallpaper_backend, wallpaper_sync_root=tmp_path / "wallpaper-sync",
        )
        apps.append(app)
        app.start()
        return app

    try:
        yield start, store, default_storage
    finally:
        for app in reversed(apps):
            app.shutdown()
        QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)


def _read_ini(path):
    parser = configparser.ConfigParser(interpolation=None)
    assert parser.read(path, encoding="utf-8")
    return parser


def test_wallpaper_settings_round_trip_case_sensitive_form_bindings(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    original = store.load()
    assert not original.wallpaper_sync_enabled and not original.wallpaper_restore_on_exit
    assert original.wallpaper_owner_instance_id == "" and original.wallpaper_bindings == {}
    bindings = {
        "cloudPet": str(tmp_path / "壁纸 one.png"),
        "cloudPet:moonForm": str(tmp_path / "100% full.jpg"),
        "cloudPet:rainForm": str(tmp_path / "rain.webp"),
    }
    settings = replace(original, wallpaper_bindings=bindings, wallpaper_sync_enabled=True,
                       wallpaper_restore_on_exit=True, wallpaper_owner_instance_id=SECOND)
    store.save(settings)
    assert "[wallpaper.bindings]" in store.path.read_text(encoding="utf-8")
    assert store.load() == settings


def test_host_wallpaper_follows_committed_owner_and_restores_on_close(desktop, tmp_path, qtbot):
    start, store, root = desktop
    shutil.copytree(resource_root() / "pets" / "songyu", root / "pets" / "songyu")
    paths = []
    for name in ("red", "green", "blue"):
        image = QImage(8, 8, QImage.Format.Format_RGB32)
        image.fill(QColor(name))
        path = tmp_path / f"{name}.png"
        assert image.save(str(path))
        paths.append(path)
    original, pet_default, bell = paths
    class Desktop:
        current = WallpaperSnapshot(original, "10", "0")

        def snapshot(self):
            return self.current

        def apply(self, snapshot, *, expected):
            assert self.current.same_picture_and_layout(expected)
            self.current = snapshot

    backend = Desktop()
    settings = AppSettings(form_switch_mode="instant", wallpaper_owner_instance_id=SECOND,
                           wallpaper_bindings={"songyu": str(pet_default), "songyu:bell": str(bell)})
    app = start(settings, wallpaper_backend=backend)
    owner = app.spawn_pet("songyu", instance_id=SECOND)
    app.dispatch_menu(MenuCommand("wallpaper_sync_enabled", True))
    qtbot.waitUntil(lambda: backend.current.path.read_bytes() == pet_default.read_bytes())
    app.dispatch_menu(MenuCommand("form", "bell", instance_id=SECOND))
    qtbot.waitUntil(lambda: backend.current.path.read_bytes() == bell.read_bytes())
    assert owner.committed_context == ("songyu", "bell", owner.generation)
    events = []
    owner.contextCommitted.connect(lambda *args: events.append(args))
    hub = app.ui.open_hub("gallery")
    hub.browse("shiyi")
    app.dispatch_menu(MenuCommand("preview_action", "bellWave", instance_id=SECOND))
    qtbot.wait(450)
    assert events == [] and backend.current.path.read_bytes() == bell.read_bytes()
    app.close_instance(SECOND)
    qtbot.waitUntil(lambda: backend.current.path == original)
    assert store.load().wallpaper_sync_enabled


def test_cache_only_storage_can_migrate_from_display_settings_in_both_directions(desktop, tmp_path, qtbot, monkeypatch):
    start, _, default_root = desktop
    app = start()
    cache = Path("wallpapers") / "catalog.json"
    (default_root / cache).parent.mkdir(parents=True, exist_ok=True)
    (default_root / cache).write_text("{}", encoding="utf-8")
    assert app.storage_usage().pack_count == 0
    choose_yes = Mock(return_value=QMessageBox.StandardButton.Yes)
    monkeypatch.setattr(QMessageBox, "question", choose_yes)
    target = tmp_path / "new-storage"
    app._prompt_change_storage_directory(target)
    qtbot.waitUntil(lambda: not app.storage_migration.is_busy)
    assert (target / cache).read_bytes() == b"{}" and not (default_root / cache).exists()
    app._prompt_reset_storage_directory()
    qtbot.waitUntil(lambda: not app.storage_migration.is_busy)
    assert (default_root / cache).read_bytes() == b"{}" and not (target / cache).exists()
    assert choose_yes.call_count == 2


def _addon_zip(frame_ms):
    atlas = QImage(128, 64, QImage.Format.Format_ARGB32)
    atlas.fill(QColor("#9f5e55"))
    buffer = QBuffer()
    assert buffer.open(QIODevice.OpenModeFlag.WriteOnly)
    assert atlas.save(buffer, "WEBP")
    definition = {
        "schemaVersion": 1, "petId": "shiyi", "addonId": "wide-spells", "displayName": "Wide spells",
        "atlases": {"wide": {"path": "wide.webp", "cellWidth": 64, "cellHeight": 64}},
        "actions": {
            "cosmicUltimate": {
                "label": "Cosmic ultimate", "role": "interaction", "frameCount": 2, "frameMs": frame_ms,
                "layers": [{"atlas": "wide", "row": 0, "startColumn": 0,
                            "anchorX": 32, "anchorY": 63, "hitTest": True}],
            },
        },
        "formAdditions": {"default": {"interactionActions": ["cosmicUltimate"]}},
    }
    archive = BytesIO()
    with ZipFile(archive, "w") as packaged:
        packaged.writestr("wide-spells/addon.json", json.dumps(definition))
        packaged.writestr("wide-spells/wide.webp", bytes(buffer.data()))
    return archive.getvalue()


@pytest.mark.parametrize("version_line", ["schema_version = 10\n", ""], ids=["v10", "unversioned"])
def test_legacy_ini_migrates_camel_case_once_on_save(tmp_path, version_line):
    store = SettingsStore(tmp_path / "settings.ini")
    pack = _install_test_pet(tmp_path / "pets", "cloudPet", "Cloud pet")
    manifest = pack / "pet.json"
    manifest.write_text(manifest.read_text(encoding="utf-8").replace('"waving"', '"waveHand"'), encoding="utf-8")
    original = (
        f"[settings]\n{version_line}pet_id = cloudPet\nscreen_name = DisplayTwo\n"
        "relative_x = 0.32\nrelative_y = 0.78\nscale_percent = 135\n"
        "voice_on_click_enabled = no\nanimation_speed = fast\n"
        "[pet.cloudPet]\naction_weights = waveHand:42\n"
    ).encode("utf-8")
    store.path.write_bytes(original)

    migrated = store.load()
    assert store.load() == migrated
    assert store.path.read_bytes() == original
    assert migrated.active_instances == ("main",)
    assert migrated.primary_instance_id == "main"
    assert migrated.instances == {
        "main": InstanceSettings("main", "cloudPet", "DisplayTwo", 0.32, 0.78, 135),
    }
    assert migrated.pet_id == "cloudPet" and migrated.scale_percent == 135
    assert not migrated.voice_on_click_enabled and migrated.animation_speed == "fast"
    assert migrated.pet_overrides == {"cloudPet": PetOverrides(action_weights={"waveHand": 42})}

    store.save(migrated)
    ini = _read_ini(store.path)
    assert set(ini.sections()) == {"settings", "instance.main", "pet.cloudPet"}
    assert ini["settings"]["schema_version"] == "11"
    assert ini["settings"]["active_instances"] == "main"
    assert ini["settings"]["primary_instance_id"] == "main"
    assert {"pet_id", "screen_name", "relative_x", "relative_y", "scale_percent"}.isdisjoint(ini["settings"])
    assert ini["pet.cloudPet"]["action_weights"] == "waveHand:42"
    assert store.load() == migrated


def test_v11_skips_bad_records_without_collapsing_two_copies_of_one_pet(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text(
        "[settings]\nschema_version = 11\nactive_instances = p_C3,p_a4,p_a2,main,p_C3,../bad,p_a5\n"
        "primary_instance_id = p_a4\nui_theme = dark\n"
        "[instance.p_C3]\npet_id = cloudPet\nscreen_name = DisplayTwo\nrelative_x = .35\n"
        "form_id = moonForm\npinned_wallpaper = shiyi\n"
        "[instance.p_a4]\npet_id = ../invalid\n"
        "[instance.main]\npet_id = cloudPet\nrelative_x = nan\nscale_percent = 135\n"
        "[instance.../bad]\npet_id = shiyi\n"
        "[instance.p_a5]\nrelative_y = .35\n",
        encoding="utf-8",
    )

    settings = store.load()
    assert settings.active_instances == ("p_C3", "main")
    assert settings.primary_instance_id == "p_C3"
    assert settings.instances == {
        "p_C3": InstanceSettings(
            "p_C3", "cloudPet", "DisplayTwo", 0.35, form_id="moonForm", pinned_wallpaper="shiyi",
        ),
        "main": InstanceSettings("main", "cloudPet", scale_percent=135),
    }
    assert settings.ui_theme == "dark"

    store.save(settings)
    ini = _read_ini(store.path)
    assert set(ini.sections()) == {"settings", "instance.main", "instance.p_C3"}
    assert ini["settings"]["active_instances"] == "p_C3,main"
    assert store.load() == settings


def test_v11_explicit_empty_active_list_round_trips(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text(
        "[settings]\nschema_version = 11\nactive_instances =\nprimary_instance_id =\nui_theme = light\n",
        encoding="utf-8",
    )

    settings = store.load()
    assert settings.active_instances == () and settings.primary_instance_id == ""
    assert settings.instances == {} and settings.ui_theme == "light"
    store.save(settings)
    assert _read_ini(store.path).sections() == ["settings"]
    assert store.load() == settings


@pytest.mark.parametrize("malformed_record, sibling_indent", [
    ("pet_id = cloudPet\nnot a setting\n", ""),
    ("pet_id = cloudPet\nPET_ID = lakePet\n", ""),
    ("pet_id = cloudPet\n[instance.p_bad]\npet_id = lakePet\n", ""),
    ("    pet_id = cloudPet\n    not a setting\n", "  "),
], ids=["malformed option", "duplicate option", "duplicate section", "indented sibling"])
def test_v11_parser_errors_are_isolated_to_the_malformed_instance(tmp_path, malformed_record, sibling_indent):
    store = SettingsStore(tmp_path / "settings.ini")
    original = (
        "[settings]\nschema_version = 11\nactive_instances = p_bad,p_Be,main\n"
        "primary_instance_id = p_bad\nui_theme = dark\n"
        f"[instance.p_bad]\n{malformed_record}"
        f"{sibling_indent}[instance.p_Be]\npet_id = lakePet\nscreen_name = DisplayTwo\n"
        "    [this is a continuation]\n[instance.main]\npet_id = cloudPet\nscale_percent = 125\n"
    )
    store.path.write_text(original, encoding="utf-8")

    settings = store.load()
    assert settings.active_instances == ("p_Be", "main") and settings.primary_instance_id == "p_Be"
    assert settings.instances == {
        "p_Be": InstanceSettings("p_Be", "lakePet", "DisplayTwo\n[this is a continuation]"),
        "main": InstanceSettings("main", "cloudPet", scale_percent=125),
    }
    assert settings.ui_theme == "dark"
    assert store.path.read_text(encoding="utf-8") == original


@pytest.mark.parametrize("schema_version, global_error", [
    (10, ""), (11, "duplicate_key = 1\nduplicate_key = 2\n"),
])
def test_malformed_instance_recovery_still_requires_valid_v11_globals(tmp_path, schema_version, global_error):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text(
        f"[settings]\nschema_version = {schema_version}\nui_theme = dark\n{global_error}"
        "[instance.p_bad]\ninvalid setting\n",
        encoding="utf-8",
    )

    assert store.load() == AppSettings()


def test_failed_v11_save_preserves_legacy_bytes_and_cleans_temporary_file(tmp_path, monkeypatch):
    store = SettingsStore(tmp_path / "settings.ini")
    original = b"[settings]\r\nschema_version = 10\r\npet_id = cloudPet\r\n"
    store.path.write_bytes(original)
    updated = replace(store.load(), sound_enabled=False)

    def fail_replace(path, destination):
        assert destination == store.path and path.parent == store.path.parent
        assert b"[instance.main]" in path.read_bytes()
        raise PermissionError("settings.ini is locked")

    monkeypatch.setattr(_pack_archive_io, "durable_pack_replace", fail_replace)
    with pytest.raises(PermissionError, match="settings.ini is locked"):
        store.save(updated)

    assert store.path.read_bytes() == original
    assert list(tmp_path.iterdir()) == [store.path]
    assert store.load().sound_enabled


def test_offline_storage_refresh_preserves_each_request_until_drive_returns(
    desktop, qapp, qtbot, tmp_path, monkeypatch,
):
    start, store, default_storage = desktop
    external = tmp_path / "external"
    screen = qapp.primaryScreen().name() or "screen-0"
    requested = {
        "main": InstanceSettings("main", "cloudPet", screen, 0.35, 0.45, 115, "cloudForm"),
        SECOND: InstanceSettings(SECOND, "lakePet", screen, 0.65, 0.55, 140, "lakeForm"),
    }
    settings = AppSettings(
        active_instances=("main", SECOND), primary_instance_id=SECOND, instances=requested,
        pack_storage_dir=str(external),
    )
    anchor_exists = storage_service._anchor_exists
    monkeypatch.setattr(storage_service, "_anchor_exists", lambda path: path != external and anchor_exists(path))
    app = start(settings)
    assert app.storage_fallback_reason
    assert app.active_storage_root() == default_storage
    assert {pet.pet_id for pet in app.instance_router.instances.values()} == {"shiyi"}

    for _ in range(2):
        app.dispatch_menu(MenuCommand("refresh_pets"))
    app.dispatch_menu(MenuCommand("toggle", True, "menu_details_enabled"))

    saved = store.load()
    assert saved.menu_details_enabled and saved.pack_storage_dir == str(external)
    assert saved.active_instances == ("main", SECOND) and saved.primary_instance_id == SECOND
    assert saved.instances == requested
    live = dict(app.instance_router.instances)
    positions = {instance_id: pet.window.pos() for instance_id, pet in live.items()}

    for placement in requested.values():
        pack = _install_test_pet(external / "pets", placement.pet_id, placement.pet_id)
        manifest = pack / "pet.json"
        definition = json.loads(manifest.read_text(encoding="utf-8"))
        form = definition["forms"]["default"].copy()
        del form["gazeAction"]
        definition["forms"][placement.form_id] = form
        definition["transformations"] = {
            "changeForm": {
                "label": "Change form", "fromForm": "default", "toForm": placement.form_id,
                "enterAction": "waving", "exitAction": "jumping",
                "residentActions": [{"action": "waiting", "weight": 1}],
                "minDurationMs": 1000, "maxDurationMs": 2000, "showInMenu": True,
            },
        }
        manifest.write_text(json.dumps(definition, ensure_ascii=False), encoding="utf-8")
    monkeypatch.setattr(storage_service, "_anchor_exists", anchor_exists)
    with qtbot.waitSignal(app.storage_migration.migrationCompleted, timeout=6000) as restored:
        app.dispatch_menu(MenuCommand("refresh_pets"))

    assert restored.args[0] is True
    assert app.active_storage_root() == external and not app.storage_fallback_reason
    assert app.instance_router.instances == live and app.primary_instance is live[SECOND]
    assert store.load() == saved
    for instance_id, pet in live.items():
        placement = requested[instance_id]
        assert pet.catalog.manifest_path.parent == external / "pets" / placement.pet_id
        assert pet.stable_form_id == placement.form_id
        assert pet.window.pos() == positions[instance_id] and pet.window.scale_percent == placement.scale_percent
        assert pet.window.isVisible() and pet.animation_timer.isActive()


def test_spawn_focus_primary_and_runtime_only_close_survive_restart(desktop):
    start, store, _ = desktop
    app = start(AppSettings())
    main = app.primary_instance
    placement = InstanceSettings(SECOND, "shiyi", scale_percent=125, relative_x=0.55, relative_y=0.45)
    second = app.spawn_pet("shiyi", instance_id=SECOND, placement=placement, focus=False)
    assert isinstance(second, PetInstance) and second.instance_id == SECOND
    assert second.window.scale_percent == 125
    assert app.instance_router.resolve_target() is main

    generated = app.spawn_pet("shiyi")
    assert re.fullmatch(r"p_[0-9a-f]{32}", generated.instance_id)
    assert app.instance_router.focused_instance is generated
    assert app.window is main.window and app.catalog is main.catalog

    app.set_primary(SECOND)
    assert app.primary_instance is second
    assert app.window is second.window and app.catalog is second.catalog
    assert app.settings.scale_percent == second.window.scale_percent

    app.hide_all_instances()
    assert not any(pet.window.isVisible() for pet in (main, second, generated))
    app.show_all_instances()
    assert all(pet.window.isVisible() for pet in (main, second, generated))

    previous = store.path.read_bytes()
    assert app.close_instance(generated.instance_id, persist=False) is True
    assert app.instance_router.get(generated.instance_id) is None
    assert not generated.window.isVisible()
    assert store.path.read_bytes() == previous
    live_again = app.restore_instances()
    assert tuple(pet.instance_id for pet in live_again) == ("main", SECOND, generated.instance_id)
    assert live_again[-1] is not generated and live_again[-1].window.isVisible()
    app.shutdown()

    restored = start()
    assert tuple(restored.instance_router.instances) == ("main", SECOND, generated.instance_id)
    assert restored.primary_instance.instance_id == SECOND
    assert restored.window.scale_percent == 125
    assert restored.instance_router.get(SECOND) is not second


def test_persistently_closing_last_pet_restores_an_empty_desktop(desktop, qapp, qtbot, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    quit_loop = Mock()
    monkeypatch.setattr(qapp, "quit", quit_loop)
    second = app.spawn_pet("shiyi", instance_id=SECOND)

    assert app.close_instance("main") is True
    assert app.primary_instance is second and second.window.isVisible()
    assert app.close_instance(SECOND) is True
    assert app.close_instance(SECOND) is False
    assert app.primary_instance is None and not app.instance_router.instances
    assert app.tray.shown and not app.hook.stopped
    assert store.load().active_instances == ()
    quit_loop.assert_not_called()
    app.shutdown()

    restored = start()
    assert restored.primary_instance is None and not restored.instance_router.instances
    assert restored.tray.shown and restored.hook.started
    restored.hide_all_instances()
    restored.show_all_instances()
    new_pet = restored.spawn_pet("shiyi", instance_id=SECOND)
    assert restored.primary_instance is new_pet and new_pet.window.isVisible()
    assert store.load().active_instances == (SECOND,)
    assert restored.close_instance(SECOND)

    restored.activate()
    hub = restored.ui.hub
    assert hub is not None and hub.isVisible() and hub.page_key == "gallery"
    use_pet = hub.page.findChild(QAbstractButton, "usePet")
    assert use_pet is not None and use_pet.isVisible() and use_pet.isEnabled()
    qtbot.mouseClick(use_pet, Qt.MouseButton.LeftButton)
    summoned = restored.primary_instance
    assert summoned is not None and summoned.pet_id == "shiyi" and summoned.window.isVisible()
    assert store.load().active_instances == (summoned.instance_id,)
    quit_loop.assert_not_called()


def test_request_quit_hides_and_stops_both_instances_before_one_final_save(desktop, qapp, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    pets = (app.primary_instance, app.spawn_pet("shiyi", instance_id=SECOND))
    assert all(pet.window.isVisible() and pet.animation_timer.isActive() for pet in pets)

    stops = []
    rescale = []
    for pet in pets:
        pet.preview_scale(125)
        assert pet.window.scale_percent == 125
        stop_audio = Mock(wraps=pet._stop_action_audio)
        close_voice = Mock(wraps=pet.voice.close)
        resize_frame = Mock(wraps=pet._rescale_current_frame)
        monkeypatch.setattr(pet, "_stop_action_audio", stop_audio)
        monkeypatch.setattr(pet.voice, "close", close_voice)
        monkeypatch.setattr(pet, "_rescale_current_frame", resize_frame)
        stops.extend((stop_audio, close_voice))
        rescale.append(resize_frame)
    release_music = Mock(wraps=app.music.release_media)
    monkeypatch.setattr(app.music, "release_media", release_music)
    save = Mock(wraps=store.save)
    monkeypatch.setattr(store, "save", save)

    def assert_all_hidden():
        assert app.tray.hidden and all(not pet.window.isVisible() for pet in pets)
        assert all(pet.is_closing and not pet.animation_timer.isActive() for pet in pets)
        assert all(stop.called for stop in stops)

    quit_loop = Mock(side_effect=assert_all_hidden)
    monkeypatch.setattr(qapp, "quit", quit_loop)

    app.request_quit()
    quit_loop.assert_called_once_with()
    save.assert_not_called()
    assert app.tray.hidden
    for pet in pets:
        assert pet.is_closing and not pet.window.isVisible()
        assert not any(timer.isActive() for timer in (
            pet.animation_timer, pet.gaze_timer, pet.wander_timer, pet.autonomous_timer,
        ))
    assert all(not resize_frame.called for resize_frame in rescale)
    release_music.assert_called_once_with()

    app.update_instance_settings(SECOND, scale_percent=200)
    assert app.restore_instances() == []
    assert not app._refresh_pets(notify=False)
    app.request_quit()
    app.shutdown()
    app.shutdown()
    quit_loop.assert_called_once_with()
    save.assert_called_once()
    assert app.hook.stopped
    saved = store.load()
    assert saved.active_instances == ("main", SECOND)
    assert all(record.scale_percent == 100 for record in saved.instances.values())


def test_drag_updates_from_two_pets_share_one_debounced_save(desktop, qapp, qtbot, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    first = app.primary_instance
    second = app.spawn_pet("shiyi", instance_id=SECOND)
    original = store.load()
    save = Mock(wraps=store.save)
    monkeypatch.setattr(store, "save", save)
    area = qapp.primaryScreen().availableGeometry()

    for pet, offset in [(first, 10), (second, 145)]:
        position = area.topLeft() + QPoint(offset, offset)
        pet.window.drag_started.emit()
        pet.window.drag_moved.emit(position + QPoint(5, 0))
        pet.window.drag_finished.emit(position)

    assert app._settings_save_timer.isActive()
    save.assert_not_called()
    assert store.load() == original
    expected = {
        pet.instance_id: (
            (pet.window.body_global_rect().center().x() - area.x()) / area.width(),
            (pet.window.body_global_rect().center().y() - area.y()) / area.height(),
        )
        for pet in (first, second)
    }
    assert expected["main"] != expected[SECOND]
    qtbot.waitUntil(lambda: save.call_count > 0)
    save.assert_called_once()
    assert not app._settings_save_timer.isActive()
    saved = store.load()
    for instance_id, position in expected.items():
        assert position != (original.instances[instance_id].relative_x, original.instances[instance_id].relative_y)
        current = saved.instances[instance_id]
        assert (current.relative_x, current.relative_y) == pytest.approx(position, abs=1e-5)


@pytest.mark.parametrize("failure_at", ["window-stage", "runtime-commit", "registry-publish"])
def test_pack_reload_rolls_back_two_copies_when_transaction_fails(desktop, qtbot, monkeypatch, failure_at):
    start, store, root = desktop
    standard = _install_test_pet(root / "pets", "cloudPet", "Cloud pet")
    hd = _install_test_pet(root / "hd-packs", "cloudPet", "Cloud pet HD")
    app = start(AppSettings(pet_id="cloudPet"))
    first = app.primary_instance
    second = app.spawn_pet("cloudPet", instance_id=SECOND)
    unaffected = app.spawn_pet("shiyi", instance_id=THIRD)
    app.dispatch_menu(MenuCommand("action", "waving", instance_id=THIRD))
    waving = unaffected.catalog.frame_request_key("waving", 0)
    qtbot.waitUntil(lambda: (
        unaffected.timeline.action == "waving" and unaffected.window.current_frame.identity == waving
    ))
    pets = (first, second, unaffected)
    catalogs = tuple(pet.catalog for pet in pets)
    frames = tuple(pet.window.current_frame for pet in pets)
    positions = tuple(pet.window.pos() for pet in pets)
    revisions = tuple(pet.pack_revision for pet in pets)
    timelines = tuple(pet.timeline for pet in pets)
    snapshot = app.pet_registry.snapshot
    old_ini = store.path.read_bytes()
    set_frame = second.window.set_frame
    rejected = []

    def fail_candidate_frame(frame, *args, **kwargs):
        if frame is not frames[1] and not rejected:
            assert first.window.current_frame is not frames[0]
            assert unaffected.animation_timer.isActive()
            assert unaffected.current_action == "waving"
            rejected.append("window-stage")
            raise OSError("injected reload failure")
        return set_frame(frame, *args, **kwargs)

    command = MenuCommand("pack_tier_mode", "hd", "cloudPet")
    with monkeypatch.context() as patch:
        if failure_at == "window-stage":
            patch.setattr(second.window, "set_frame", fail_candidate_frame)
        elif failure_at == "runtime-commit":
            finish_reload = second._finish_reload

            def fail_second_commit(*args, **kwargs):
                finish_reload(*args, **kwargs)
                assert all(pet.catalog.manifest_path.parent == hd for pet in (first, second))
                assert unaffected.animation_timer.isActive() and unaffected.current_action == "waving"
                rejected.append("runtime-commit")
                raise OSError("injected reload failure")

            patch.setattr(second, "_finish_reload", fail_second_commit)
        else:
            publish_snapshot = app.pet_registry.publish_snapshot

            def fail_after_publication(candidate):
                publish_snapshot(candidate)
                if candidate is not snapshot:
                    assert app.pet_registry.snapshot is candidate
                    assert candidate.by_id("cloudPet").manifest_path.parent == hd
                    assert all(pet.catalog.manifest_path.parent == hd for pet in (first, second))
                    rejected.append("registry-publish")
                    raise OSError("injected reload failure")

            patch.setattr(app.pet_registry, "publish_snapshot", fail_after_publication)
        with pytest.raises(OSError, match="injected reload failure"):
            app.dispatch_menu(command)

    assert rejected == [failure_at]
    assert app.pet_registry.snapshot is app._pet_snapshot is store.pet_snapshot is snapshot
    assert store.path.read_bytes() == old_ini
    for pet, catalog, frame, position, revision in zip(pets, catalogs, frames, positions, revisions):
        assert pet.catalog is catalog
        assert pet.window.current_frame is frame
        assert pet.window.pos() == position and pet.pack_revision == revision
        assert pet.animation_timer.isActive()
    assert tuple(pet.timeline for pet in pets) == timelines
    assert all(pet.catalog.manifest_path.parent == standard for pet in (first, second))

    app.dispatch_menu(command)
    assert all(pet.catalog.manifest_path.parent == hd for pet in (first, second))
    assert "cloudPet" in store.load().hd_pack_pets
    assert unaffected.catalog is catalogs[2] and unaffected.animation_timer.isActive()
    assert unaffected.current_action == "waving"


def test_manual_refresh_cannot_activate_pending_install_before_verification(desktop, tmp_path, monkeypatch):
    start, store, root = desktop
    current = _install_test_pet(root / "pets", "cloudPet", "Verified cloud pet")
    candidate = _install_test_pet(tmp_path / "download", "cloudPet", "Pending cloud pet")
    archive = BytesIO()
    with ZipFile(archive, "w") as packaged:
        for path in candidate.iterdir():
            packaged.write(path, f"{candidate.name}/{path.name}")
    payload = archive.getvalue()
    variant = CloudPackVariant(
        tier="standard", download_url="https://example.test/cloudPet.zip",
        size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest(),
    )
    app = start(AppSettings(pet_id="cloudPet"))
    first = app.primary_instance
    second = app.spawn_pet("cloudPet", instance_id=SECOND)
    pets = (first, second)
    catalogs = tuple(pet.catalog for pet in pets)
    snapshot = app.pet_registry.snapshot
    old_ini = store.path.read_bytes()
    scan = Mock(wraps=app.pet_registry.refresh_with_selected)
    monkeypatch.setattr(app.pet_registry, "refresh_with_selected", scan)

    transaction = download_and_install_store_pack(
        "cloudPet", variant, root / "pets", opener=lambda *_args, **_kwargs: BytesIO(payload),
        file_access=app._voice_files, defer_commit=True,
    )
    assert isinstance(transaction, PackInstallTransaction)
    try:
        assert not transaction.committed
        assert "Pending cloud pet" in (current / "pet.json").read_text(encoding="utf-8")
        app.dispatch_menu(MenuCommand("refresh_pets"))

        scan.assert_not_called()
        assert app.pet_registry.snapshot is app._pet_snapshot is store.pet_snapshot is snapshot
        assert tuple(pet.catalog for pet in pets) == catalogs
        assert store.path.read_bytes() == old_ini
        assert not transaction.committed

        app._verify_pack_install(app.pet_store, "cloudPet", "standard", transaction)
        assert transaction.committed
        scan.assert_called_once()
        assert all(pet.catalog.display_name == "Pending cloud pet" and pet.animation_timer.isActive() for pet in pets)
    finally:
        transaction.rollback()


def test_reload_plan_can_be_rolled_back_twice_then_committed_once(desktop, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    first, second = app.primary_instance, app.spawn_pet("shiyi", instance_id=SECOND)
    pets = (first, second)
    instance_ids = tuple(pet.instance_id for pet in pets)
    catalogs = tuple(pet.catalog for pet in pets)
    frames = tuple(pet.window.current_frame for pet in pets)
    old_revision = first.pack_revision
    assert second.pack_revision == old_revision
    old_bytes = store.path.read_bytes()
    save = Mock(wraps=store.save)
    monkeypatch.setattr(store, "save", save)

    plan = prepare_reload(app._pet_snapshot, instance_ids, host=app)
    try:
        for pet, catalog, frame in zip(pets, catalogs, frames):
            assert pet.catalog is catalog and pet.pack_revision == old_revision
            assert pet.window.current_frame is not frame
        save.assert_not_called()
    finally:
        rollback_reload(plan)
    rollback_reload(plan)
    assert store.path.read_bytes() == old_bytes
    for pet, catalog, frame in zip(pets, catalogs, frames):
        assert pet.catalog is catalog and pet.window.current_frame is frame
        assert pet.pack_revision == old_revision and pet.animation_timer.isActive()
    save.assert_not_called()

    new_plan = prepare_reload(app._pet_snapshot, instance_ids, host=app)
    try:
        commit_reload(new_plan)
    finally:
        rollback_reload(new_plan)
    assert first.pack_revision == second.pack_revision != old_revision
    assert all(pet.catalog is not catalog and pet.animation_timer.isActive() for pet, catalog in zip(pets, catalogs))
    save.assert_called_once()


def test_addon_verification_restores_old_overlay_for_both_copies_when_settings_replace_fails(
    desktop, monkeypatch,
):
    start, store, root = desktop
    addon_root = root / "addon-packs"
    addon_dir = addon_root / "shiyi" / "wide-spells"

    def install(frame_ms, *, app=None):
        archive = _addon_zip(frame_ms)
        sha256 = hashlib.sha256(archive).hexdigest()
        entry = modular_pack_service.AddonPackEntry(
            pet_id="shiyi", addon_id="wide-spells", display_name="Wide spells", category="wide-spells",
            version="1.0.0", description="Test overlay", filename="wide-spells.zip",
            download_url="https://example.test/wide-spells.zip", sha256=sha256, size_bytes=len(archive),
        )
        with monkeypatch.context() as patch:
            patch.setattr(modular_pack_service, "urlopen", lambda *_args, **_kwargs: BytesIO(archive))
            installed = modular_pack_service.download_and_install_addon_pack(
                entry, addon_root, file_access=app._voice_files if app is not None else None,
                defer_commit=app is not None,
            )
        return installed, sha256

    assert install(42)[0] == addon_dir
    old_receipt = read_installed_pack_sha256(addon_dir)
    old_manifest = (addon_dir / "addon.json").read_bytes()
    app = start(AppSettings())
    pets = (app.primary_instance, app.spawn_pet("shiyi", instance_id=SECOND))
    catalogs = tuple(pet.catalog for pet in pets)

    def overlay_speed(pet):
        return pet.catalog.definition("cosmicUltimate").spec.frame_ms

    assert [overlay_speed(pet) for pet in pets] == [42, 42]
    snapshot = app.pet_registry.snapshot
    old_ini = store.path.read_bytes()
    transaction, pending_sha256 = install(64, app=app)
    assert isinstance(transaction, PackInstallTransaction)
    replace_file = _pack_archive_io.durable_pack_replace
    failed = []

    def fail_settings_replace(source, destination):
        if destination == store.path:
            assert [overlay_speed(pet) for pet in pets] == [64, 64]
            assert read_installed_pack_sha256(addon_dir) == pending_sha256
            failed.append(destination)
            raise PermissionError("settings unavailable while verifying addon")
        return replace_file(source, destination)

    try:
        with monkeypatch.context() as patch:
            patch.setattr(_pack_archive_io, "durable_pack_replace", fail_settings_replace)
            with pytest.raises(PermissionError, match="settings unavailable while verifying addon"):
                app.addon_packs.install_verifier("shiyi", "wide-spells", transaction)
    finally:
        transaction.rollback()

    assert failed == [store.path] and not transaction.committed
    assert (addon_dir / "addon.json").read_bytes() == old_manifest
    assert old_receipt and read_installed_pack_sha256(addon_dir) == old_receipt
    assert tuple(pet.catalog for pet in pets) == catalogs
    assert all(pet.animation_timer.isActive() and overlay_speed(pet) == 42 for pet in pets)
    assert app.pet_registry.snapshot is app._pet_snapshot is store.pet_snapshot is snapshot
    assert store.path.read_bytes() == old_ini


def test_restoring_a_committed_form_starts_its_idle_without_media(desktop, monkeypatch):
    start, store, root = desktop
    pack = root / "pets" / "songyu"
    shutil.copytree(resource_root() / "pets" / "songyu", pack)
    manifest = pack / "pet.json"
    definition = json.loads(manifest.read_text(encoding="utf-8"))
    definition["actions"]["bellIdle"]["audio"] = definition["actions"]["bellWave"]["audio"]
    manifest.write_text(json.dumps(definition, ensure_ascii=False), encoding="utf-8")
    app = start(AppSettings(form_switch_mode="instant"))
    songyu = app.spawn_pet("songyu", instance_id=SECOND)
    app.dispatch_menu(MenuCommand("form", "bell", instance_id=SECOND))
    assert songyu.stable_form_id == "bell"
    songyu.window.repaint()
    app.shutdown()
    saved = store.load()
    assert saved.instances[SECOND].form_id == "bell"
    assert saved.instances["main"].form_id in {"", "default"}
    store.save(replace(saved, sound_enabled=True, voice_enabled=True))

    started = []
    sync_music = []
    start_action = PetInstance._on_timeline_action_started
    sync_form_music = PetInstance._sync_form_music

    def record_action(pet, action):
        if pet.instance_id == SECOND:
            started.append(action)
        return start_action(pet, action)

    def record_music(pet):
        if pet.instance_id == SECOND:
            sync_music.append(pet.instance_id)
        return sync_form_music(pet)

    play_audio = Mock()
    speak = Mock(return_value=False)
    monkeypatch.setattr(PetInstance, "_on_timeline_action_started", record_action)
    monkeypatch.setattr(PetInstance, "_sync_form_music", record_music)
    monkeypatch.setattr(PetInstance, "_speak", speak)
    monkeypatch.setattr(ActionAudioPlayer, "play", play_audio)
    restored = start().instance_router.get(SECOND)

    assert restored.stable_form_id == "bell" and restored.current_action == "bellIdle"
    assert not restored.multiform.playing_form_switch and restored.animation_timer.isActive()
    assert restored.catalog.definition("bellIdle").audio_path.is_file()
    assert started and set(started) == {"bellIdle"}
    assert sync_music == []
    play_audio.assert_not_called()
    speak.assert_not_called()


def test_tuning_edit_reaches_both_copies_of_target_pet_only(desktop, monkeypatch):
    start, store, root = desktop
    _install_test_pet(root / "pets", "cloudPet", "Cloud pet")
    app = start(AppSettings(pet_id="cloudPet"))
    first = app.primary_instance
    second = app.spawn_pet("cloudPet", instance_id=SECOND)
    third = app.spawn_pet("shiyi", instance_id=THIRD)
    pets = (first, second, third)
    broadcasts = [Mock(wraps=pet._on_pet_runtime_overrides_changed) for pet in pets]
    for pet, callback in zip(pets, broadcasts):
        monkeypatch.setattr(pet, "_on_pet_runtime_overrides_changed", callback)
    timelines = tuple(pet.timeline for pet in pets)

    app.tuning.edit("cloudPet", action_weights={"waving": 42})

    for callback in broadcasts[:2]:
        callback.assert_called_once_with("cloudPet")
    broadcasts[2].assert_not_called()
    assert [pet._effective_action_weight("waving", 3) for pet in pets] == [42, 42, 3]
    assert tuple(pet.timeline for pet in pets) == timelines
    assert store.load().pet_overrides == {"cloudPet": PetOverrides(action_weights={"waving": 42})}
    assert [name for name in _read_ini(store.path).sections() if name.startswith("pet.")] == ["pet.cloudPet"]


def test_ordinary_save_retains_records_above_runtime_hard_cap(desktop):
    start, store, _ = desktop
    ids = ("main", *(f"p_{index:x}" for index in range(1, 8)))
    records = {name: InstanceSettings(name, "shiyi", scale_percent=100 + index) for index, name in enumerate(ids)}
    app = start(AppSettings(active_instances=ids, instances=records))
    _, hard_cap = app.render_resources.capacity()
    assert len(ids) > hard_cap
    assert tuple(app.instance_router.instances) == ids[:hard_cap]
    app.dispatch_menu(MenuCommand("toggle", True, "menu_details_enabled"))

    saved = store.load()
    assert saved.menu_details_enabled and saved.active_instances == ids
    assert all(saved.instances[name] == records[name] for name in ids[hard_cap:])
    assert app.close_instance(ids[0])
    assert len(app.restore_instances()) == hard_cap
    assert tuple(app.instance_router.instances) == ids[1:hard_cap + 1]
    app.shutdown()
    assert store.load().active_instances == ids[1:]


def test_overbudget_primary_stays_configured_and_restores_when_budget_allows(desktop, monkeypatch):
    start, store, root = desktop
    pack = _install_test_pet(root / "pets", "cloudPet", "Cloud pet")
    records = {
        "main": InstanceSettings("main", "cloudPet", scale_percent=125),
        SECOND: InstanceSettings(SECOND, "shiyi"),
    }
    memory_bytes = PetRegistrySnapshot.opening_memory_bytes

    def opening_memory(snapshot, pet, form, scale, dpr):
        if pet.pet_id == "cloudPet":
            return 1 << 40, 0
        return memory_bytes(snapshot, pet, form, scale, dpr)

    with monkeypatch.context() as patch:
        patch.setattr(PetRegistrySnapshot, "opening_memory_bytes", opening_memory)
        app = start(AppSettings(active_instances=("main", SECOND), instances=records))
        assert tuple(app.instance_router.instances) == (SECOND,)
        assert app.primary_instance.pet_id == "shiyi" and app.primary_instance.window.isVisible()
        assert app.pet_registry.snapshot.by_id("cloudPet").manifest_path.parent == pack
        app.dispatch_menu(MenuCommand("toggle", True, "menu_details_enabled"))
        saved = store.load()
        assert saved.active_instances == ("main", SECOND) and saved.primary_instance_id == "main"
        assert saved.instances == records

    assert [pet.instance_id for pet in app.restore_instances()] == ["main", SECOND]
    assert app.primary_instance.instance_id == "main" and app.primary_instance.pet_id == "cloudPet"
    assert app.primary_instance.window.scale_percent == 125 and app.primary_instance.window.isVisible()


@pytest.mark.parametrize("remove_pack", [False, True], ids=["active-tier", "whole-pack"])
def test_uninstall_validates_fallback_for_both_copies_before_deleting_active_pack(desktop, monkeypatch, remove_pack):
    start, store, root = desktop
    standard = _install_test_pet(root / "pets", "cloudPet", "Cloud pet")
    hd = _install_test_pet(root / "hd-packs", "cloudPet", "Cloud pet HD")
    broken_uhd = _install_test_pet(root / "uhd-packs", "cloudPet", "Cloud pet UHD")
    (broken_uhd / "pet.json").write_text("{broken", encoding="utf-8")
    app = start(AppSettings(pet_id="cloudPet", hd_pack_pets=frozenset({"cloudPet"})))
    first = app.primary_instance
    second = app.spawn_pet(
        "cloudPet", instance_id=SECOND,
        placement=InstanceSettings(SECOND, "cloudPet", scale_percent=125),
    )
    assert all(pet.catalog.manifest_path.parent == hd for pet in (first, second))
    fallback = app.pet_registry.bundled_root / "shiyi" if remove_pack else standard
    validated = set()

    def observe_fallback(pet):
        set_frame = pet.window.set_frame

        def set_fallback_frame(frame, *args, **kwargs):
            assert (hd / "pet.json").is_file()
            assert pet.window._catalog.manifest_path.parent == fallback
            assert not frame.image.isNull()
            set_frame(frame, *args, **kwargs)
            validated.add(pet.instance_id)

        return set_fallback_frame

    with monkeypatch.context() as patch:
        for pet in (first, second):
            patch.setattr(pet.window, "set_frame", observe_fallback(pet))
        command = (MenuCommand("store_remove_pet", target="cloudPet") if remove_pack
                   else MenuCommand("store_remove_variant", "hd", "cloudPet"))
        app.dispatch_menu(command)

    assert validated == {first.instance_id, second.instance_id}
    assert not hd.exists()
    assert standard.is_dir() is not remove_pack
    assert all(pet.catalog.manifest_path.parent == fallback for pet in (first, second))
    assert all(pet.animation_timer.isActive() for pet in (first, second))
    assert second.window.scale_percent == 125
    saved = store.load()
    assert saved.active_instances == ("main", SECOND)
    assert {record.pet_id for record in saved.instances.values()} == {fallback.name}
    assert "cloudPet" not in saved.hd_pack_pets | saved.uhd_pack_pets


@pytest.mark.parametrize("fail_at", ["directory_rename", "bind_second_journal", "ini_replace"])
def test_uninstall_commit_failure_restores_files_and_both_live_copies(desktop, monkeypatch, fail_at):
    start, store, root = desktop
    standard = _install_test_pet(root / "pets", "cloudPet", "Cloud pet")
    hd = _install_test_pet(root / "hd-packs", "cloudPet", "Cloud pet HD")
    original_manifests = {directory: (directory / "pet.json").read_bytes() for directory in (standard, hd)}
    app = start(AppSettings(pet_id="cloudPet", hd_pack_pets=frozenset({"cloudPet"})))
    pets = (app.primary_instance, app.spawn_pet("cloudPet", instance_id=SECOND))
    originals = [(pet.catalog, pet.window.current_frame, pet.window.pos(), pet.timeline) for pet in pets]
    assert all(catalog.manifest_path.parent == hd for catalog, *_ in originals)
    snapshot = app.pet_registry.snapshot
    old_ini = store.path.read_bytes()
    rename = _pack_archive_io.durable_pack_replace
    write_record = _pack_archive_io.write_pack_record
    failed = []

    def fail_rename(path, destination):
        if fail_at == "directory_rename" and path == hd:
            assert not standard.exists()
            failed.append(fail_at)
            raise PermissionError("pack directory is locked")
        if fail_at == "ini_replace" and destination == store.path:
            assert not standard.exists() and not hd.exists()
            failed.append(fail_at)
            raise PermissionError("settings file is locked")
        return rename(path, destination)

    def fail_second_journal(path, record):
        if (fail_at == "bind_second_journal" and path.parent == hd.parent
                and record.get("previous_settings_digest") is not None):
            assert not standard.exists() and not hd.exists()
            first_record, = standard.parent.glob(".removal-*.json")
            assert _pack_archive_io.read_pack_record(first_record)["previous_settings_digest"] is not None
            failed.append(fail_at)
            raise PermissionError("removal record is locked")
        return write_record(path, record)

    with monkeypatch.context() as patch:
        patch.setattr(_pack_archive_io, "durable_pack_replace", fail_rename)
        patch.setattr(_pack_archive_io, "write_pack_record", fail_second_journal)
        save = Mock(wraps=store.save)
        patch.setattr(store, "save", save)
        app.dispatch_menu(MenuCommand("store_remove_pet", target="cloudPet"))
        if fail_at == "directory_rename":
            save.assert_not_called()
        else:
            save.assert_called_once()

    assert failed == [fail_at]
    assert app.pet_registry.snapshot is app._pet_snapshot is store.pet_snapshot is snapshot
    assert store.path.read_bytes() == old_ini
    for directory, manifest in original_manifests.items():
        assert (directory / "pet.json").read_bytes() == manifest
        assert not list(directory.parent.glob(".removed-*"))
        assert not list(directory.parent.glob(".removal-*.json"))
    for pet, (catalog, frame, position, timeline) in zip(pets, originals):
        assert pet.catalog is catalog and pet.window.current_frame is frame and pet.timeline is timeline
        assert pet.window.pos() == position and pet.animation_timer.isActive()


def test_uninstall_waits_for_inflight_reader_without_blocking_the_gui(desktop, qtbot, monkeypatch):
    start, store, root = desktop
    standard = _install_test_pet(root / "pets", "cloudPet", "Cloud pet")
    hd = _install_test_pet(root / "hd-packs", "cloudPet", "Cloud pet HD")
    app = start(AppSettings(pet_id="cloudPet", hd_pack_pets=frozenset({"cloudPet"})))
    first, second = app.primary_instance, app.spawn_pet("cloudPet", instance_id=SECOND)
    pets = (first, second)
    catalogs = tuple(pet.catalog for pet in pets)
    assert all(catalog.manifest_path.parent == hd for catalog in catalogs)
    old_ini = store.path.read_bytes()
    old_snapshot = app.pet_registry.snapshot
    old_revision = first.pack_revision
    entered, release, exited = Event(), Event(), Event()
    save = Mock(wraps=store.save)
    monkeypatch.setattr(store, "save", save)

    def read_old_pack():
        try:
            with (hd / "pet.json").open("rb") as manifest:
                if manifest.read(1):
                    entered.set()
                    release.wait(10)
        finally:
            exited.set()

    first._preloader.request_lookahead("hold-uninstall-reader", read_old_pack)
    try:
        assert entered.wait(5), "render worker never opened old pack"
        with qtbot.waitSignal(app.pet_store.packRemoved, timeout=6000) as removed:
            app.dispatch_menu(MenuCommand("store_remove_variant", "hd", "cloudPet"))
            gui_pulse = Event()
            QTimer.singleShot(0, gui_pulse.set)
            qtbot.waitUntil(gui_pulse.is_set)

            assert not exited.is_set()
            assert (hd / "pet.json").is_file()
            assert app.pet_registry.snapshot is old_snapshot
            assert tuple(pet.catalog for pet in pets) == catalogs
            assert all(pet.window.isVisible() and not pet.animation_timer.isActive() for pet in pets)
            assert store.path.read_bytes() == old_ini
            save.assert_not_called()
            release.set()
    finally:
        release.set()

    assert exited.is_set() and removed.args == ["cloudPet", "hd"]
    assert not hd.exists()
    assert all(pet.catalog.manifest_path.parent == standard and pet.animation_timer.isActive() for pet in pets)
    assert first.pack_revision == second.pack_revision != old_revision
    assert "cloudPet" not in store.load().hd_pack_pets
    save.assert_called_once()


@pytest.mark.parametrize("fail_commit", [False, True], ids=["commit", "rollback"])
def test_storage_migration_rebinds_two_pets_or_restores_both_on_commit_failure(
    desktop, tmp_path, qtbot, monkeypatch, fail_commit,
):
    start, store, _ = desktop
    source, target = tmp_path / "source", tmp_path / "destination"
    source_first = _install_test_pet(source / "pets", "cloudPet", "Cloud pet")
    source_second = _install_test_pet(source / "pets", "lakePet", "Lake pet")
    expected_sha256 = "a" * 64
    (source_first / ".pack-receipt.json").write_text(json.dumps({"sha256": expected_sha256}), encoding="utf-8")
    assert read_installed_pack_sha256(source_first) == expected_sha256
    source_manifests = [(pack / "pet.json").read_bytes() for pack in (source_first, source_second)]
    prior_destination = _install_test_pet(target / "pets", "cloudPet", "Previously in destination")
    prior_destination_bytes = (prior_destination / "pet.json").read_bytes()
    app = start(AppSettings(pet_id="cloudPet", pack_storage_dir=str(source)), storage=source)
    first = app.primary_instance
    second = app.spawn_pet(
        "lakePet", instance_id=SECOND,
        placement=InstanceSettings(SECOND, "lakePet", scale_percent=125),
    )
    old_catalogs = first.catalog, second.catalog
    old_snapshot = app.pet_registry.snapshot
    old_addon_root = app.pet_registry.addon_root
    assert old_addon_root == source / "addon-packs"
    old_ini = store.path.read_bytes()
    preparations_at_save = []
    original_save = store.save

    def save_after_staging(settings):
        if settings.pack_storage_dir == str(target):
            for directory in (source_first, source_second):
                assert (directory / "pet.json").is_file()
            paths = (first.window._catalog.manifest_path.parent, second.window._catalog.manifest_path.parent)
            preparations_at_save.append(paths)
            if fail_commit:
                raise PermissionError("settings unavailable during storage commit")
        return original_save(settings)

    with monkeypatch.context() as patch:
        patch.setattr(store, "save", save_after_staging)
        with qtbot.waitSignal(app.storage_migration.migrationCompleted, timeout=6000) as completed:
            assert app.switch_pack_storage(target, migrate_existing=True)

    target_second = target / "pets" / "lakePet"
    assert preparations_at_save == [(prior_destination, target_second)]
    assert completed.args[0] is not fail_commit
    assert second.window.scale_percent == 125
    assert first.animation_timer.isActive() and second.animation_timer.isActive()
    if fail_commit:
        assert "settings unavailable during storage commit" in completed.args[1]
        assert app.active_storage_root() == source
        assert app.pet_registry.addon_root == old_addon_root
        assert app.pet_registry.snapshot is old_snapshot
        assert first.catalog is old_catalogs[0] and second.catalog is old_catalogs[1]
        assert store.path.read_bytes() == old_ini
        assert [(pack / "pet.json").read_bytes() for pack in (source_first, source_second)] == source_manifests
        assert (prior_destination / "pet.json").read_bytes() == prior_destination_bytes
        assert not read_installed_pack_sha256(prior_destination)
        assert not target_second.exists()
    else:
        assert app.active_storage_root() == target
        assert app.pet_registry.addon_root == target / "addon-packs"
        assert first.catalog.manifest_path.parent == prior_destination
        assert second.catalog.manifest_path.parent == target_second
        assert not source_first.exists() and not source_second.exists()
        assert [(pack / "pet.json").read_bytes() for pack in (prior_destination, target_second)] == source_manifests
        assert read_installed_pack_sha256(prior_destination) == expected_sha256
        saved = store.load()
        assert saved.pack_storage_dir == str(target)
        assert saved.active_instances == ("main", SECOND)
        assert saved.instances[SECOND].pet_id == "lakePet"


def test_v07_future_settings_survive_autosave_and_final_shutdown(desktop, qtbot):
    start, store, _ = desktop
    future = b"[settings]\nschema_version=900\nui_theme=future\n"
    store.path.write_bytes(future)
    app = start()
    app._settings_save_timer.setInterval(1)
    app._schedule_save_settings()
    qtbot.waitUntil(lambda: not app._settings_save_timer.isActive())
    assert store.path.read_bytes() == future
    with pytest.raises(OSError):
        app._save_settings()
    app.shutdown()
    assert store.save_generation == 0 and store.path.read_bytes() == future

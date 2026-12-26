import configparser
from dataclasses import replace
import json
from pathlib import Path
from unittest.mock import Mock, patch

import pytest

from app_support import FakeHook, FakeStartup, FakeTray, _install_test_pet
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry, PetRegistrySnapshot
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, CURRENT_SCHEMA_VERSION, PetOverrides, SettingsStore


def sections(path):
    parser = configparser.ConfigParser(interpolation=None)
    parser.read(path, encoding="utf8")
    return {key: dict(parser[key]) for key in parser.sections()}


@pytest.mark.parametrize("version", range(1, 8))
def test_legacy_ini_retains_all_preferences_in_v11_sections(tmp_path, version):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text(f"[settings]\nschema_version={version}\npet_id=songyu\nsound_enabled=no\n"
                          "animation_speed=slow\nrelative_y=.125\n", encoding="utf8")
    expected = AppSettings(pet_id="songyu", sound_enabled=False, animation_speed="slow", relative_y=.125)
    assert store.load() == expected
    store.save(expected)
    ini = sections(store.path)
    assert list(ini) == ["settings", "instance.main"]
    assert ini["settings"]["schema_version"] == str(CURRENT_SCHEMA_VERSION) == "11"
    assert ini["settings"]["active_instances"] == ini["settings"]["primary_instance_id"] == "main"
    assert ini["instance.main"]["pet_id"] == "songyu"
    assert ini["instance.main"]["relative_y"] == "0.125"
    assert "pet_overrides" not in ini["settings"]


def test_sparse_overrides_round_trip_per_pet(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    changed = AppSettings(pet_id="shiyi", voice_on_click_enabled=False, pet_overrides={
        "ziling": PetOverrides({"whiteForm": 35, "amethystDance": 20},
                              {"burstLeft": 0, "burstRight": 0, "salute": 18},
                              frozenset({"exitWhite", "enterWhite"})),
        "songyu": PetOverrides(muted_actions=frozenset({"summonBell"})),
        "shiyi": PetOverrides(),
    })
    store.save(changed)
    saved = sections(store.path)
    assert set(saved) == {"settings", "instance.main", "pet.ziling", "pet.songyu"}
    assert saved["pet.ziling"] == dict(form_weights="whiteForm:35", action_weights="burstLeft:0,burstRight:0",
                                      muted_actions="enterWhite,exitWhite")
    assert saved["pet.songyu"] == {"muted_actions": "summonBell"}
    loaded = store.load()
    assert loaded.pet_id == "shiyi"
    assert loaded.overrides_for("ziling").count == 5
    assert loaded.overrides_for("shiyi") == PetOverrides()
    store.save(replace(loaded, pet_overrides={}))
    assert set(sections(store.path)) == {"settings", "instance.main"}
    assert not store.load().voice_on_click_enabled


def test_invalid_entries_drop_independently_and_fixed_actions_remain_muteable(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text(
        "[settings]\nschema_version=8\nsound_enabled=no\n"
        "[pet.ziling]\nform_weights=whiteForm:777,default:-9,bogus:4\n"
        "action_weights=pipaCast:-9,veilTouch:101,enterWhite:5,missing:7,salute:2.5,bad\n"
        "muted_actions=enterWhite,enterWhite,formShiftOverlay,unknown,pipaCast\n"
        "[pet.../invalid]\nmuted_actions=pipaCast\n[pet.unknown]\naction_weights=spell:7\n",
        encoding="utf8")
    result = store.load()
    assert result.sound_enabled is False
    assert result.pet_overrides == {"ziling": PetOverrides(
        {"whiteForm": 100, "default": 0}, {"pipaCast": 0, "veilTouch": 100},
        frozenset({"enterWhite", "formShiftOverlay", "pipaCast"}))}


def test_hand_edited_all_zero_forms_recover_without_discarding_action_tuning(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text("[settings]\n[pet.songyu]\nform_weights=default:0,bell:0,guzheng:0\n"
                          "action_weights=bellWave:0\nmuted_actions=bellWave\n", encoding="utf8")
    assert store.load().overrides_for("songyu") == PetOverrides(
        {}, {"bellWave": 0}, frozenset({"bellWave"}))


def test_failed_replace_preserves_previous_contents_and_discards_only_new_tempfile(tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    previous = store.path.read_bytes()
    with (
        patch("shiyi_desktop_pet._pack_archive_io.durable_pack_replace", side_effect=OSError("locked")),
        pytest.raises(OSError),
    ):
        store.save(AppSettings(pet_overrides={"ziling": PetOverrides(action_weights={"pipaCast": 0})}))
    assert store.path.read_bytes() == previous
    assert list(tmp_path.iterdir()) == [store.path]


def test_sparse_action_override_matching_only_one_form_default_is_retained(tmp_path):
    pet = PetRegistry._load_definition(resource_root() / "pets" / "songyu", is_bundled=True)
    forms = tuple(
        replace(form, interaction_actions=(*form.interaction_actions, "bellWave"))
        if form.key == pet.default_form else form for form in pet.forms
    )
    store = SettingsStore(tmp_path / "settings.ini")
    store.pet_snapshot = PetRegistrySnapshot((replace(pet, forms=forms),), ())
    store.save(AppSettings(pet_overrides={
        "songyu": PetOverrides(action_weights={"blowTea": 22, "bellWave": 30})
    }))
    assert sections(store.path)["pet.songyu"] == {"action_weights": "bellWave:30"}
    assert store.load().overrides_for("songyu") == PetOverrides(action_weights={"bellWave": 30})


@pytest.mark.parametrize("read_failure", ("manifest", "root"))
def test_unavailable_pet_overrides_survive_an_unrelated_save_and_failed_refresh(
    qapp, tmp_path, monkeypatch, read_failure
):
    bundled_root = tmp_path / "bundled"
    user_root = tmp_path / "pets"
    _install_test_pet(bundled_root, "shiyi", "Shiyi")
    manifest = _install_test_pet(user_root, "visitor", "Visitor") / "pet.json"
    registry = PetRegistry(bundled_root, user_root, validator=AnimationCatalog.load_definition)
    store = SettingsStore(tmp_path / "settings.ini")
    store.path.write_text(
        "[settings]\nschema_version=8\npet_id=visitor\n"
        "[pet.visitor]\naction_weights=waving:9,jumping:-1,future:25,broken:bad\n",
        encoding="utf8",
    )
    read_text = Path.read_text
    iterdir = Path.iterdir

    def unreadable_manifest(path, *args, **kwargs):
        if path == manifest:
            raise PermissionError("pet pack is temporarily unavailable")
        return read_text(path, *args, **kwargs)

    def unreadable_root(path):
        if path == user_root:
            raise PermissionError("pet directory is temporarily unavailable")
        return iterdir(path)

    with monkeypatch.context() as mock:
        if read_failure == "manifest":
            mock.setattr(Path, "read_text", unreadable_manifest)
        else:
            mock.setattr(Path, "iterdir", unreadable_root)
        app = DesktopPetApplication(
            qapp, settings_store=store, startup_manager=FakeStartup(), pet_registry=registry,
            hook_factory=FakeHook, tray_factory=FakeTray, audio_player=Mock(spec=ActionAudioPlayer),
        )

    try:
        assert app.catalog.pet_id == "shiyi"
        app.dispatch_menu(MenuCommand("ui_theme", "dark"))
        store.drain()
        pending = sections(store.path)
        assert pending["instance.main"]["pet_id"] == "visitor"
        assert pending["pet.visitor"] == {"action_weights": "future:25,jumping:0,waving:9"}

        # Simulate an updated pack whose default now matches the previously saved weight.
        contents = json.loads(manifest.read_text(encoding="utf8"))
        contents["actions"]["waving"]["autoplayWeight"] = 9
        manifest.write_text(json.dumps(contents, ensure_ascii=False), encoding="utf8")
        previous_snapshot = registry.snapshot
        previous_settings = store.path.read_bytes()

        def fail_save(settings):
            raise OSError("settings is temporarily locked")

        with monkeypatch.context() as mock:
            mock.setattr(store, "save", fail_save)
            with pytest.raises(OSError, match="temporarily locked"):
                app.dispatch_menu(MenuCommand("refresh_pets"))
        assert app.catalog.pet_id == "shiyi"
        assert registry.snapshot is store.pet_snapshot is previous_snapshot
        assert app.settings.overrides_for("visitor").action_weights == {"future": 25, "jumping": 0, "waving": 9}
        assert store.path.read_bytes() == previous_settings

        app.dispatch_menu(MenuCommand("refresh_pets"))
        assert app.catalog.pet_id == "visitor"
        assert store.pet_snapshot is registry.snapshot
        assert app.settings.overrides_for("visitor") == PetOverrides(action_weights={"jumping": 0})
        updated = sections(store.path)
        assert updated["instance.main"]["pet_id"] == "visitor"
        assert updated["settings"]["ui_theme"] == "dark"
        assert updated["pet.visitor"] == {"action_weights": "jumping:0"}
        assert SettingsStore(store.path).load().overrides_for("visitor") == PetOverrides(
            action_weights={"jumping": 0}
        )
    finally:
        app.shutdown()

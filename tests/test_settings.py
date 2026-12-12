from dataclasses import replace
from pathlib import Path

import pytest

from shiyi_desktop_pet.settings import AppSettings, CURRENT_SCHEMA_VERSION, SettingsStore


class FakeLogger:
    def __init__(self):
        self.warnings = []

    def warning(self, message, *args):
        self.warnings.append((message, args))


def test_first_launch_defaults_match_approved_design(tmp_path: Path):
    settings = SettingsStore(tmp_path / "settings.ini").load()
    assert settings == AppSettings(
        schema_version=CURRENT_SCHEMA_VERSION, pet_id="shiyi", wander_enabled=False,
        wander_intensity="standard", gaze_enabled=True, gaze_mode="active",
        autonomous_actions_enabled=True,
        hover_digits_enabled=True, always_on_top=True, sound_enabled=True, menu_details_enabled=False,
        scale_percent=100, animation_speed="normal", movement_speed="normal",
        effects_quality="full",
        screen_name="", relative_x=0.85, relative_y=0.75,
    )


def test_round_trip_and_corrupt_file_fallback(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")
    changed = AppSettings(
        pet_id="ziling",
        wander_enabled=True,
        wander_intensity="quiet",
        menu_details_enabled=True,
        scale_percent=125,
    )
    store.save(changed)
    assert store.load().wander_enabled
    assert store.load().pet_id == "ziling"
    assert store.load().wander_intensity == "quiet"
    assert store.load().menu_details_enabled is True
    store.path.write_text("not-an-ini", encoding="utf-8")
    assert store.load().scale_percent == 100


def test_older_schema_is_migrated_with_new_defaults(tmp_path: Path):
    path = tmp_path / "settings.ini"
    path.write_text("[settings]\nschema_version=0\nwander_enabled=true\n", encoding="utf-8")
    loaded = SettingsStore(path).load()
    assert loaded.schema_version == CURRENT_SCHEMA_VERSION
    assert loaded.autonomous_actions_enabled is True
    assert loaded.pet_id == "shiyi"
    assert loaded.wander_enabled is True
    assert loaded.wander_intensity == "standard"
    assert loaded.gaze_enabled is True
    assert loaded.gaze_mode == "active"
    assert loaded.menu_details_enabled is False


def test_unknown_but_valid_pet_id_is_preserved_for_dynamic_registry(tmp_path: Path):
    path = tmp_path / "settings.ini"
    path.write_text("[settings]\nschema_version=2\npet_id=new_pet\n", encoding="utf-8")

    assert SettingsStore(path).load().pet_id == "new_pet"


@pytest.mark.parametrize("version", [8, 9])
def test_click_voice_default_and_saved_preference(version, tmp_path):
    store = SettingsStore(tmp_path / "settings.ini")
    section = f"[settings]\nschema_version={version}\nvoice_autoplay_enabled=false\n"
    store.path.write_text(section, encoding="utf-8")
    settings = store.load()
    assert settings.voice_on_click_enabled and not settings.voice_autoplay_enabled

    store.path.write_text(section + "voice_on_click_enabled=false\n", encoding="utf-8")
    settings = store.load()
    assert not settings.voice_on_click_enabled
    store.save(settings)
    assert store.load() == settings


def test_camel_case_v4_pet_id_is_preserved_when_loaded(tmp_path: Path):
    path = tmp_path / "settings.ini"
    path.write_text(
        "[settings]\nschema_version=7\npet_id=multiformV4\n",
        encoding="utf-8",
    )

    assert SettingsStore(path).load().pet_id == "multiformV4"


def test_camel_case_v4_pet_id_round_trips_trimmed_without_case_loss(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")

    store.save(replace(AppSettings(), pet_id="  multiformV4  "))

    assert store.load().pet_id == "multiformV4"


def test_invalid_values_are_normalized_and_future_schema_falls_back(tmp_path: Path):
    path = tmp_path / "settings.ini"
    path.write_text(
        "[settings]\nschema_version=2\npet_id=../unsafe\nscale_percent=301\n"
        "animation_speed=turbo\nwander_intensity=chaotic\n"
        "relative_x=2\nrelative_y=-1\n",
        encoding="utf-8",
    )
    settings = SettingsStore(path).load()
    assert settings.scale_percent == 100
    assert settings.pet_id == "shiyi"
    assert settings.animation_speed == "normal"
    assert settings.wander_intensity == "standard"
    assert (settings.relative_x, settings.relative_y) == (1.0, 0.0)

    path.write_text("[settings]\nscale_percent=49\n", encoding="utf-8")
    assert SettingsStore(path).load().scale_percent == 100

    for valid_scale in (50, 98, 175, 250, 300):
        store = SettingsStore(path)
        store.save(replace(AppSettings(), scale_percent=valid_scale))
        assert store.load().scale_percent == valid_scale

    path.write_text(
        f"[settings]\nschema_version={CURRENT_SCHEMA_VERSION + 1}\nwander_enabled=true\n",
        encoding="utf-8",
    )
    assert SettingsStore(path).load() == AppSettings()


def test_gaze_mode_round_trips_and_invalid_values_use_active_default(tmp_path: Path):
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings(gaze_mode="always"))
    assert store.load().gaze_mode == "always"

    store.path.write_text(
        "[settings]\nschema_version=5\ngaze_mode=unknown\n",
        encoding="utf-8",
    )
    assert store.load().gaze_mode == "active"


@pytest.mark.parametrize("quality", ("full", "simplified"))
def test_effects_quality_round_trips(tmp_path: Path, quality: str):
    store = SettingsStore(tmp_path / "settings.ini")

    store.save(replace(AppSettings(), effects_quality=quality))

    assert store.load().effects_quality == quality


def test_invalid_effects_quality_falls_back_to_full(tmp_path: Path):
    path = tmp_path / "settings.ini"
    path.write_text(
        "[settings]\nschema_version=7\neffects_quality=cinematic\n",
        encoding="utf-8",
    )

    assert SettingsStore(path).load().effects_quality == "full"


def test_non_finite_relative_positions_fall_back_to_defaults(tmp_path: Path):
    path = tmp_path / "settings.ini"
    path.write_text("[settings]\nrelative_x=nan\nrelative_y=inf\n", encoding="utf-8")
    settings = SettingsStore(path).load()
    assert (settings.relative_x, settings.relative_y) == (0.85, 0.75)


def test_malformed_schema_version_warns_and_returns_all_defaults(tmp_path: Path):
    path = tmp_path / "settings.ini"
    logger = FakeLogger()
    path.write_text("[settings]\nschema_version=not-a-number\nwander_enabled=true\n", encoding="utf-8")

    assert SettingsStore(path, logger).load() == AppSettings()
    assert len(logger.warnings) == 1
    assert path in logger.warnings[0][1]
    assert "schema version" in str(logger.warnings[0][1]).lower()


def test_blank_schema_version_warns_and_returns_all_defaults(tmp_path: Path):
    path = tmp_path / "settings.ini"
    logger = FakeLogger()
    path.write_text("[settings]\nschema_version=\nwander_enabled=true\n", encoding="utf-8")

    assert SettingsStore(path, logger).load() == AppSettings()
    assert len(logger.warnings) == 1


def test_missing_schema_is_compatible_but_invalid_boolean_and_unknown_keys_default(tmp_path: Path):
    path = tmp_path / "settings.ini"
    path.write_text("[settings]\nwander_enabled=maybe\nunknown=value\n", encoding="utf-8")

    assert SettingsStore(path).load() == AppSettings()


def test_missing_settings_section_warns_and_returns_defaults(tmp_path: Path):
    path = tmp_path / "settings.ini"
    logger = FakeLogger()
    path.write_text("[other]\nwander_enabled=true\n", encoding="utf-8")

    assert SettingsStore(path, logger).load() == AppSettings()
    assert len(logger.warnings) == 1
    assert path in logger.warnings[0][1]


@pytest.mark.parametrize("phase", ["direct", "load", "external", "interrupted", "numeric"])
def test_v07_future_settings_never_overwritten(tmp_path, phase):
    store = SettingsStore(tmp_path / "settings.ini")
    future = b"[settings]\r\nschema_version = 1000\r\nunknown_key = keep\r\n"
    if phase == "external":
        store.save(AppSettings())
        store.load()
    if phase == "interrupted":
        future += b"[partial"
    if phase == "numeric":
        future = future.replace(b"1000", b"1_000")
    store.path.write_bytes(future)
    if phase == "load":
        assert store.load() == AppSettings()
    generation = store.save_generation
    with pytest.raises(OSError):
        store.save(AppSettings(wander_enabled=True))
    assert store.save_generation == generation and store.path.read_bytes() == future
    assert list(tmp_path.iterdir()) == [store.path]


def test_v07_unreadable_settings_reject_save(tmp_path, exclusive_read_lock):
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(AppSettings())
    original = store.path.read_bytes()
    with exclusive_read_lock(store.path), pytest.raises(OSError):
        store.save(AppSettings(wander_enabled=True))
    assert store.path.read_bytes() == original


@pytest.mark.parametrize("fault", ["rebuild", "backup", "proof", "legacy"])
def test_v08_keep_damaged_settings_and_require_proof(tmp_path, monkeypatch, fault):
    store = SettingsStore(tmp_path / "settings.ini")
    data = b"[damaged\r\n\xff"
    if fault == "proof":
        data = b"[settings]\npack_install_transaction = uncertain\n"
    elif fault == "legacy":
        data = b"[settings]\nschema_version = 0\n"
    store.path.write_bytes(data)
    if fault == "backup":
        def reject(*args, **kwargs):
            raise PermissionError("backup failed")

        monkeypatch.setattr(store, "_preserve_damaged", reject)
    if fault in ("backup", "proof"):
        with pytest.raises(OSError):
            store.save(AppSettings())
        assert store.path.read_bytes() == data and store.save_generation == 0
    else:
        store.save(AppSettings(wander_enabled=True))
        assert store.load().wander_enabled and store.save_generation == 1
        assert [path.read_bytes() for path in tmp_path.glob("*.bak")] == ([] if fault == "legacy" else [data])


@pytest.mark.parametrize("bindings_damage", ["none", "invalid-line", "duplicate-section", "invalid-option"])
@pytest.mark.parametrize("proof", ["absent", "retained", "new-install"])
def test_wallpaper_bindings_parse_damage_is_backed_up_without_losing_settings(tmp_path, bindings_damage, proof):
    from hashlib import sha256

    store = SettingsStore(tmp_path / "settings.ini")
    previous, history, candidate = "a" * 32, "b" * 32, "c" * 32
    lines = "[settings]\r\nschema_version = 11\r\nwander_enabled = true\r\n"
    if proof != "absent":
        lines += f"pack_install_transaction = {previous}\r\npack_install_previous_transactions = {history}\r\n"
    image_path = tmp_path / "wallpaper.png"
    bindings = {"shiyi:whiteForm": str(image_path)}
    lines += f"\r\n[wallpaper.bindings]\r\nshiyi:whiteForm = {image_path}\r\n"
    if bindings_damage == "invalid-line":
        lines += "truncated binding\r\n"
    elif bindings_damage == "duplicate-section":
        lines += "[wallpaper.bindings]\r\n"
    elif bindings_damage == "invalid-option":
        lines += "invalid:binding:id = image.png\r\nsecond =\r\n"
    lines += "\r\n[instance.main]\r\npet_id = shiyi\r\nscale_percent = 125\r\n"
    raw = lines.encode("utf-8")
    store.path.write_bytes(raw)
    loaded = store.load()
    assert loaded.wander_enabled and loaded.scale_percent == 125
    expected_bindings = bindings if bindings_damage in ("none", "invalid-option") else {}
    assert loaded.wallpaper_bindings == expected_bindings
    state = store.read_install_state()
    assert state is not None and state.digest == sha256(raw).hexdigest()
    assert state.transaction_id == (previous if proof != "absent" else "")
    expected_backups = [] if bindings_damage == "none" else [raw]

    def prepare_install(settings_digest):
        assert settings_digest == state.digest
        assert [path.read_bytes() for path in tmp_path.glob("*.bak")] == expected_backups
        assert store.path.read_bytes() == raw

    if proof == "new-install":
        with store.committing_install(candidate, prepare_install):
            store.save(loaded)
    else:
        store.save(loaded)
    assert [path.read_bytes() for path in tmp_path.glob("*.bak")] == expected_backups
    assert store.save_generation == 1
    assert store.load() == loaded
    new_state = store.read_install_state()
    assert new_state is not None
    assert new_state.transaction_id == {"absent": "", "retained": previous, "new-install": candidate}[proof]
    assert new_state.previous_transaction_ids == {
        "absent": frozenset(), "retained": {history}, "new-install": {history, previous},
    }[proof]


def test_wallpaper_bindings_backup_failure_preserves_original_before_install_prepare(tmp_path, monkeypatch):
    from shiyi_desktop_pet import settings as settings_module

    store = SettingsStore(tmp_path / "settings.ini")
    previous, candidate = "a" * 32, "c" * 32
    raw = (
        f"[settings]\nschema_version = 11\npack_install_transaction = {previous}\n"
        "[wallpaper.bindings]\ntruncated binding\n"
    ).encode("utf-8")
    store.path.write_bytes(raw)
    open_temporary = settings_module.NamedTemporaryFile

    def fail_backup(*args, **kwargs):
        if kwargs.get("suffix") == ".bak":
            raise PermissionError("backup write denied")
        return open_temporary(*args, **kwargs)

    def prepare_install(_):
        pytest.fail("install prepare called before preserving settings")

    monkeypatch.setattr(settings_module, "NamedTemporaryFile", fail_backup)
    with store.committing_install(candidate, prepare_install), pytest.raises(PermissionError, match="backup write denied"):
        store.save(store.load())
    assert store.path.read_bytes() == raw and store.save_generation == 0
    assert store.read_install_state().transaction_id == previous
    assert list(tmp_path.iterdir()) == [store.path]


@pytest.mark.parametrize("proof", ["pack_install_transaction", "pack_install_previous_transactions"])
def test_wallpaper_bindings_damage_does_not_allow_invalid_install_proof_replacement(tmp_path, proof):
    store = SettingsStore(tmp_path / "settings.ini")
    raw = (
        f"[settings]\nschema_version = 11\n{proof} = malformed\n"
        "[wallpaper.bindings]\ntruncated binding\n"
    ).encode("utf-8")
    store.path.write_bytes(raw)
    assert store.read_install_state() is None
    with pytest.raises(OSError):
        store.save(store.load())
    with store.committing_install("c" * 32, lambda _: pytest.fail("invalid install proof replaced")):
        with pytest.raises(OSError):
            store.save(store.load())
    assert store.path.read_bytes() == raw and store.save_generation == 0
    assert list(tmp_path.iterdir()) == [store.path]


def test_wallpaper_bindings_damage_does_not_discard_pending_retirement_proof(tmp_path):
    from threading import Event

    store = SettingsStore(tmp_path / "settings.ini")
    transaction, retirement = "a" * 32, Event()
    with store.committing_install(transaction, lambda _: retirement):
        store.save(AppSettings(wander_enabled=True))
    assert store.read_install_state().transaction_id == transaction
    raw = b"[settings]\nschema_version = 11\n[wallpaper.bindings]\ntruncated binding\n"
    store.path.write_bytes(raw)
    assert store.read_install_state().transaction_id == ""
    with pytest.raises(OSError):
        store.save(store.load())
    assert store.path.read_bytes() == raw and store.save_generation == 1
    assert list(tmp_path.iterdir()) == [store.path]

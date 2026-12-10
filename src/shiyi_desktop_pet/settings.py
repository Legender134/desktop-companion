"""Versioned, per-user persistence for desktop-pet settings."""

from __future__ import annotations

import configparser
import logging
import math
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, fields, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import Protocol

from .pet_registry import PetRegistry, PetRegistrySnapshot, is_valid_pet_id
from .product import DEFAULT_PET_ID
from .resource_locator import resource_root
from .tuning_catalog import TuningCatalog


CURRENT_SCHEMA_VERSION = 10
MIN_SCALE_PERCENT = 50
MAX_SCALE_PERCENT = 300
VALID_SCALES = frozenset(range(MIN_SCALE_PERCENT, MAX_SCALE_PERCENT + 1))
VALID_SPEEDS = frozenset({"slow", "normal", "fast"})
VALID_WANDER_INTENSITIES = frozenset({"quiet", "standard", "active"})
VALID_GAZE_MODES = frozenset({"active", "always"})
VALID_EFFECTS_QUALITIES = frozenset({"full", "simplified"})
VALID_UI_THEMES = frozenset({"system", "dark", "light"})
VALID_FORM_SWITCH_MODES = frozenset({"instant", "transition"})
VALID_FORM_MUSIC_MODES = frozenset({"action_audio", "music_library"})


def clamp_scale_percent(value: int) -> int:
    return min(MAX_SCALE_PERCENT, max(MIN_SCALE_PERCENT, value))


class Logger(Protocol):
    def warning(self, message: str, *args: object) -> None: ...


@dataclass(frozen=True)
class PetOverrides:
    form_weights: dict[str, int] = field(default_factory=dict)
    action_weights: dict[str, int] = field(default_factory=dict)
    muted_actions: frozenset[str] = frozenset()

    @property
    def count(self) -> int:
        return len(self.form_weights) + len(self.action_weights) + len(self.muted_actions)

    def normalized(self, catalog: TuningCatalog | None = None) -> PetOverrides:
        forms = _clamped_weights(self.form_weights)
        actions = _clamped_weights(self.action_weights)
        muted = frozenset(key for key in self.muted_actions if is_valid_pet_id(key))
        if catalog is None:
            return PetOverrides(forms, actions, muted)

        forms = {key: value for key, value in forms.items()
                 if key in catalog.form_defaults and value != catalog.form_defaults[key]}
        if not any(forms.get(key, value) for key, value in catalog.form_defaults.items()):
            forms.clear()
        actions = {key: value for key, value in actions.items()
                   if key in catalog.action_defaults and not catalog.action_matches_default(key, value)}
        return PetOverrides(forms, actions, muted & catalog.mute_ids)


def _clamped_weights(weights: Mapping[str, int]) -> dict[str, int]:
    return {key: min(100, max(0, weight)) for key, weight in weights.items()
            if is_valid_pet_id(key) and type(weight) is int}


@dataclass(frozen=True)
class AppSettings:
    schema_version: int = CURRENT_SCHEMA_VERSION
    pet_id: str = DEFAULT_PET_ID
    wander_enabled: bool = False
    wander_intensity: str = "standard"
    gaze_enabled: bool = True
    gaze_mode: str = "active"
    autonomous_actions_enabled: bool = True
    auto_form_switch_enabled: bool = True
    hover_digits_enabled: bool = True
    always_on_top: bool = True
    sound_enabled: bool = True
    menu_details_enabled: bool = False
    auto_update_check_enabled: bool = True
    scale_percent: int = 100
    animation_speed: str = "normal"
    movement_speed: str = "normal"
    effects_quality: str = "full"
    screen_name: str = ""
    relative_x: float = 0.85
    relative_y: float = 0.75
    ui_theme: str = "system"
    form_switch_mode: str = "transition"
    form_music_mode: str = "action_audio"
    hd_pack_pets: frozenset[str] = frozenset()
    uhd_pack_pets: frozenset[str] = frozenset()
    pet_overrides: dict[str, PetOverrides] = field(default_factory=dict)
    voice_enabled: bool = True
    voice_volume: float = 0.85
    voice_subtitles_enabled: bool = True
    voice_autoplay_enabled: bool = True
    voice_on_click_enabled: bool = True
    pack_storage_dir: str = ""

    def overrides_for(self, pet_id: str) -> PetOverrides:
        return self.pet_overrides.get(pet_id, PetOverrides())

    def validated_overrides(self, snapshot: PetRegistrySnapshot) -> dict[str, PetOverrides]:
        result = {}
        for pet_id, overrides in self.pet_overrides.items():
            if not is_valid_pet_id(pet_id) or not isinstance(overrides, PetOverrides):
                continue
            pet = snapshot.by_id(pet_id)
            if pet is not None and pet.pet_id == pet_id:
                tuning = overrides.normalized(TuningCatalog(pet))
            elif (not snapshot.scan_complete or pet_id in snapshot.unavailable_pet_ids
                  or (pet is None and pet_id.lower() in snapshot.unavailable_pet_ids)):
                # A temporary read failure can hide a pack without uninstalling it.
                tuning = overrides.normalized()
            else:
                continue
            if tuning.count:
                result[pet_id] = tuning
        return result


def _read_weights(value: str) -> dict[str, int]:
    result = {}
    for item in value.split(","):
        key, separator, raw = item.strip().partition(":")
        if separator and key.strip():
            try:
                result[key.strip()] = int(raw.strip())
            except ValueError:
                continue
    return result


class SettingsStore:
    """Load and atomically save settings at a caller-selected user path."""

    def __init__(self, path: Path, logger: Logger | None = None) -> None:
        self.path = Path(path)
        self._logger = logger or logging.getLogger(__name__)
        self.pet_snapshot: PetRegistrySnapshot | None = None

    @contextmanager
    def using_pet_snapshot(self, snapshot: PetRegistrySnapshot) -> Iterator[None]:
        previous = self.pet_snapshot
        self.pet_snapshot = snapshot
        try:
            yield
        finally:
            self.pet_snapshot = previous

    def _installed_catalog(self, pet_id: str, settings: AppSettings | None = None) -> TuningCatalog | None:
        # Standalone stores have no published registry. Prefer the selected tier.
        base_root = self.path.parent
        custom = (settings.pack_storage_dir.strip() if settings is not None else "")
        if custom:
            try:
                candidate = Path(custom)
                if candidate.is_absolute() and candidate.is_dir():
                    base_root = candidate
            except OSError:
                pass
        uhd = (base_root / "uhd-packs", False)
        hd = (base_root / "hd-packs", False)
        roots = [(resource_root() / "pets", True), (base_root / "pets", False)]
        if base_root != self.path.parent:
            roots.append((self.path.parent / "pets", False))
        if settings and pet_id in settings.uhd_pack_pets:
            roots.insert(0, uhd)
        elif settings and pet_id in settings.hd_pack_pets:
            roots.insert(0, hd)
        for root, bundled in dict.fromkeys([*roots, uhd, hd]):
            try:
                pet = PetRegistry._load_definition(root / pet_id, is_bundled=bundled)
            except (OSError, UnicodeError, ValueError, TypeError):
                continue
            if pet.pet_id == pet_id:
                return TuningCatalog(pet)
        return None

    def _validated_overrides(self, settings: AppSettings) -> dict[str, PetOverrides]:
        if self.pet_snapshot is not None:
            return settings.validated_overrides(self.pet_snapshot)
        result = {}
        for pet_id, overrides in settings.pet_overrides.items():
            if not is_valid_pet_id(pet_id) or not isinstance(overrides, PetOverrides):
                continue
            catalog = self._installed_catalog(pet_id, settings)
            if catalog is not None:
                tuning = overrides.normalized(catalog)
                if tuning.count:
                    result[pet_id] = tuning
        return result

    def load(self, *, defer_pet_validation: bool = False) -> AppSettings:
        if not self.path.exists():
            return AppSettings()

        parser = configparser.ConfigParser(interpolation=None)
        try:
            with self.path.open("r", encoding="utf-8") as settings_file:
                parser.read_file(settings_file)
            if "settings" not in parser:
                raise ValueError("missing [settings] section")
            schema_version = self._read_schema_version(parser["settings"])
            if schema_version > CURRENT_SCHEMA_VERSION:
                raise ValueError(f"unsupported schema version {schema_version}")
            if schema_version < 0:
                raise ValueError(f"invalid schema version {schema_version}")
            return self._load_known_schema(parser, defer_pet_validation)
        except (OSError, UnicodeError, configparser.Error, ValueError) as error:
            self._logger.warning("Could not load settings from %s: %s", self.path, error)
            return AppSettings()

    def save(self, settings: AppSettings) -> None:
        normalized = self._normalize(settings)
        parser = configparser.ConfigParser(interpolation=None)
        parser["settings"] = {
            item.name: (
                ",".join(sorted(getattr(normalized, item.name)))
                if item.name in {"hd_pack_pets", "uhd_pack_pets"}
                else str(getattr(normalized, item.name))
            )
            for item in fields(normalized)
            if item.name != "pet_overrides"
        }
        for pet_id, overrides in sorted(self._validated_overrides(settings).items()):
            values = {}
            for key in ("form_weights", "action_weights"):
                weights = getattr(overrides, key)
                if weights:
                    values[key] = ",".join(f"{k}:{v}" for k, v in sorted(weights.items()))
            if overrides.muted_actions:
                values["muted_actions"] = ",".join(sorted(overrides.muted_actions))
            parser[f"pet.{pet_id}"] = values

        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=self.path.parent,
                                    prefix=f"{self.path.name}.", suffix=".tmp", delete=False) as settings_file:
                temporary_path = Path(settings_file.name)
                parser.write(settings_file)
            temporary_path.replace(self.path)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _load_known_schema(self, parser: configparser.ConfigParser, defer_pet_validation: bool) -> AppSettings:
        """Overlay older schemas' known values on current defaults."""
        defaults = AppSettings()
        section = parser["settings"]
        values = {item.name: getattr(defaults, item.name) for item in fields(defaults)}
        theme = section.get("ui_theme", defaults.ui_theme).strip().lower()
        values["ui_theme"] = theme if theme in VALID_UI_THEMES else defaults.ui_theme
        switch_mode = section.get("form_switch_mode", defaults.form_switch_mode).strip().lower()
        values["form_switch_mode"] = (
            switch_mode if switch_mode in VALID_FORM_SWITCH_MODES else defaults.form_switch_mode
        )
        form_music_mode = section.get("form_music_mode", defaults.form_music_mode).strip().lower()
        values["form_music_mode"] = (
            form_music_mode
            if form_music_mode in VALID_FORM_MUSIC_MODES
            else defaults.form_music_mode
        )
        pet_id = section.get("pet_id", defaults.pet_id).strip()
        values["pet_id"] = pet_id if is_valid_pet_id(pet_id) else defaults.pet_id
        values["wander_enabled"] = self._read_bool(section, "wander_enabled", defaults.wander_enabled)
        wander_intensity = section.get(
            "wander_intensity", defaults.wander_intensity
        ).lower()
        values["wander_intensity"] = (
            wander_intensity
            if wander_intensity in VALID_WANDER_INTENSITIES
            else defaults.wander_intensity
        )
        values["gaze_enabled"] = self._read_bool(section, "gaze_enabled", defaults.gaze_enabled)
        gaze_mode = section.get("gaze_mode", defaults.gaze_mode).lower()
        values["gaze_mode"] = (
            gaze_mode if gaze_mode in VALID_GAZE_MODES else defaults.gaze_mode
        )
        values["autonomous_actions_enabled"] = self._read_bool(
            section,
            "autonomous_actions_enabled",
            defaults.autonomous_actions_enabled,
        )
        values["auto_form_switch_enabled"] = self._read_bool(
            section,
            "auto_form_switch_enabled",
            defaults.auto_form_switch_enabled,
        )
        values["hover_digits_enabled"] = self._read_bool(
            section, "hover_digits_enabled", defaults.hover_digits_enabled
        )
        values["always_on_top"] = self._read_bool(section, "always_on_top", defaults.always_on_top)
        values["sound_enabled"] = self._read_bool(section, "sound_enabled", defaults.sound_enabled)
        values["voice_enabled"] = self._read_bool(section, "voice_enabled", defaults.voice_enabled)
        values["voice_volume"] = self._clamp(
            self._read_float(section, "voice_volume", defaults.voice_volume), defaults.voice_volume
        )
        values["voice_subtitles_enabled"] = self._read_bool(
            section, "voice_subtitles_enabled", defaults.voice_subtitles_enabled
        )
        values["voice_autoplay_enabled"] = self._read_bool(
            section, "voice_autoplay_enabled", defaults.voice_autoplay_enabled
        )
        values["voice_on_click_enabled"] = self._read_bool(
            section, "voice_on_click_enabled", defaults.voice_on_click_enabled
        )
        values["menu_details_enabled"] = self._read_bool(
            section, "menu_details_enabled", defaults.menu_details_enabled
        )
        values["auto_update_check_enabled"] = self._read_bool(
            section, "auto_update_check_enabled", defaults.auto_update_check_enabled
        )
        scale = self._read_int(section, "scale_percent", defaults.scale_percent)
        values["scale_percent"] = scale if scale in VALID_SCALES else defaults.scale_percent
        animation_speed = section.get("animation_speed", defaults.animation_speed).lower()
        values["animation_speed"] = (
            animation_speed if animation_speed in VALID_SPEEDS else defaults.animation_speed
        )
        movement_speed = section.get("movement_speed", defaults.movement_speed).lower()
        values["movement_speed"] = (
            movement_speed if movement_speed in VALID_SPEEDS else defaults.movement_speed
        )
        effects_quality = section.get(
            "effects_quality", defaults.effects_quality
        ).lower()
        values["effects_quality"] = (
            effects_quality
            if effects_quality in VALID_EFFECTS_QUALITIES
            else defaults.effects_quality
        )
        values["screen_name"] = section.get("screen_name", defaults.screen_name)
        values["relative_x"] = self._clamp(
            self._read_float(section, "relative_x", defaults.relative_x), defaults.relative_x
        )
        values["relative_y"] = self._clamp(
            self._read_float(section, "relative_y", defaults.relative_y), defaults.relative_y
        )
        raw_hd = section.get("hd_pack_pets", "")
        values["hd_pack_pets"] = frozenset(
            item.strip() for item in raw_hd.split(",") if item.strip() and is_valid_pet_id(item.strip())
        )
        raw_uhd = section.get("uhd_pack_pets", "")
        values["uhd_pack_pets"] = frozenset(
            item.strip() for item in raw_uhd.split(",") if item.strip() and is_valid_pet_id(item.strip())
        )
        values["hd_pack_pets"] -= values["uhd_pack_pets"]
        raw_storage_dir = section.get("pack_storage_dir", defaults.pack_storage_dir).strip()
        values["pack_storage_dir"] = SettingsStore._normalize_storage_dir(raw_storage_dir)
        overrides = {}
        for name in parser.sections():
            if not name.startswith("pet.") or not is_valid_pet_id(pet_id := name[4:]):
                continue
            pet = parser[name]
            tuning = PetOverrides(
                _read_weights(pet.get("form_weights", "")),
                _read_weights(pet.get("action_weights", "")),
                frozenset(k.strip() for k in pet.get("muted_actions", "").split(",") if k.strip()),
            ).normalized()
            if tuning.count:
                overrides[pet_id] = tuning
        loaded = AppSettings(**(values | {"pet_overrides": overrides}))
        if defer_pet_validation:
            return loaded
        return replace(loaded, pet_overrides=self._validated_overrides(loaded))

    @staticmethod
    def _read_schema_version(section: configparser.SectionProxy) -> int:
        """Read a present schema marker strictly; absent markers predate versioning."""
        if "schema_version" not in section:
            return CURRENT_SCHEMA_VERSION
        try:
            return int(section["schema_version"])
        except ValueError as error:
            raise ValueError("malformed schema version") from error

    @staticmethod
    def _read_bool(section: configparser.SectionProxy, name: str, default: bool) -> bool:
        try:
            return section.getboolean(name, fallback=default)
        except ValueError:
            return default

    @staticmethod
    def _read_int(
        section: configparser.SectionProxy, name: str, default: int
    ) -> int:
        try:
            return section.getint(name, fallback=default)
        except ValueError:
            return default

    @staticmethod
    def _read_float(section: configparser.SectionProxy, name: str, default: float) -> float:
        try:
            return section.getfloat(name, fallback=default)
        except ValueError:
            return default

    @staticmethod
    def _clamp(value: float, default: float = 0.0) -> float:
        if not math.isfinite(value):
            return default
        return min(1.0, max(0.0, value))

    @staticmethod
    def _normalize(settings: AppSettings) -> AppSettings:
        """Ensure programmatic callers persist only supported current settings."""
        def valid_pets(values):
            return frozenset(p.strip() for p in values if isinstance(p, str) and is_valid_pet_id(p.strip()))

        uhd_pets = valid_pets(settings.uhd_pack_pets)
        return AppSettings(
            schema_version=CURRENT_SCHEMA_VERSION,
            pet_id=SettingsStore._normalize_pet_id(settings.pet_id),
            wander_enabled=bool(settings.wander_enabled),
            wander_intensity=(
                settings.wander_intensity.lower()
                if settings.wander_intensity.lower() in VALID_WANDER_INTENSITIES
                else AppSettings.wander_intensity
            ),
            gaze_enabled=bool(settings.gaze_enabled),
            gaze_mode=(
                settings.gaze_mode.lower()
                if settings.gaze_mode.lower() in VALID_GAZE_MODES
                else AppSettings.gaze_mode
            ),
            autonomous_actions_enabled=bool(settings.autonomous_actions_enabled),
            auto_form_switch_enabled=bool(settings.auto_form_switch_enabled),
            hover_digits_enabled=bool(settings.hover_digits_enabled),
            always_on_top=bool(settings.always_on_top),
            sound_enabled=bool(settings.sound_enabled),
            voice_enabled=bool(settings.voice_enabled),
            voice_volume=SettingsStore._clamp(float(settings.voice_volume), AppSettings.voice_volume),
            voice_subtitles_enabled=bool(settings.voice_subtitles_enabled),
            voice_autoplay_enabled=bool(settings.voice_autoplay_enabled),
            voice_on_click_enabled=bool(settings.voice_on_click_enabled),
            menu_details_enabled=bool(settings.menu_details_enabled),
            auto_update_check_enabled=bool(settings.auto_update_check_enabled),
            scale_percent=(
                settings.scale_percent
                if type(settings.scale_percent) is int and settings.scale_percent in VALID_SCALES
                else AppSettings.scale_percent
            ),
            animation_speed=(
                settings.animation_speed.lower()
                if settings.animation_speed.lower() in VALID_SPEEDS
                else AppSettings.animation_speed
            ),
            movement_speed=(
                settings.movement_speed.lower()
                if settings.movement_speed.lower() in VALID_SPEEDS
                else AppSettings.movement_speed
            ),
            effects_quality=(
                settings.effects_quality.lower()
                if settings.effects_quality.lower() in VALID_EFFECTS_QUALITIES
                else AppSettings.effects_quality
            ),
            ui_theme=(settings.ui_theme if settings.ui_theme in VALID_UI_THEMES else AppSettings.ui_theme),
            form_switch_mode=(
                settings.form_switch_mode
                if settings.form_switch_mode in VALID_FORM_SWITCH_MODES
                else AppSettings.form_switch_mode
            ),
            form_music_mode=(
                settings.form_music_mode
                if settings.form_music_mode in VALID_FORM_MUSIC_MODES
                else AppSettings.form_music_mode
            ),
            screen_name=str(settings.screen_name),
            relative_x=SettingsStore._clamp(float(settings.relative_x), AppSettings.relative_x),
            relative_y=SettingsStore._clamp(float(settings.relative_y), AppSettings.relative_y),
            hd_pack_pets=valid_pets(settings.hd_pack_pets) - uhd_pets,
            uhd_pack_pets=uhd_pets,
            pack_storage_dir=SettingsStore._normalize_storage_dir(settings.pack_storage_dir),
        )

    @staticmethod
    def _normalize_storage_dir(value: object) -> str:
        if not isinstance(value, str):
            return ""
        text = value.strip()
        if not text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
            return ""
        return text

    @staticmethod
    def _normalize_pet_id(value: object) -> str:
        normalized = value.strip() if isinstance(value, str) else ""
        return normalized if is_valid_pet_id(normalized) else AppSettings.pet_id

"""Versioned, per-user persistence for desktop-pet settings."""

from __future__ import annotations

import configparser
import hashlib
import json
import logging
import math
import os
import re
from collections import Counter
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from threading import Event
from typing import TYPE_CHECKING, Protocol

from . import _pack_archive_io
from ._pack_archive_io import InstallSettingsState, valid_install_transaction_id
from .diagnostic_redaction import redact_sensitive_text
from .llm_provider import LLMProviderError, validate_base_url
from .persona import PetPersonaDefinition, parse_persona
from .pet_registry import PetRegistry, PetRegistrySnapshot, is_valid_pet_id
from .product import DEFAULT_PET_ID
from .resource_locator import resource_root
from .tuning_catalog import TuningCatalog

if TYPE_CHECKING:
    from .settings_writer import SettingsWriter


CURRENT_SCHEMA_VERSION = 11
MAIN_INSTANCE_ID = "main"
_INSTANCE_ID = re.compile(r"p_[0-9a-fA-F]{1,32}")
_LEGACY_INSTANCE_FIELDS = ("pet_id", "screen_name", "relative_x", "relative_y", "scale_percent")
_GLOBAL_SETTING_FIELDS = (
    "schema_version", "wander_enabled", "wander_intensity", "gaze_enabled", "gaze_mode",
    "autonomous_actions_enabled", "auto_form_switch_enabled", "hover_digits_enabled", "always_on_top",
    "sound_enabled", "menu_details_enabled", "auto_update_check_enabled", "animation_speed",
    "movement_speed", "effects_quality", "video_decode_mode", "ui_theme", "form_switch_mode", "form_music_mode",
    "voice_enabled", "voice_volume", "voice_subtitles_enabled", "voice_autoplay_enabled",
    "voice_on_click_enabled", "pack_storage_dir", "wallpaper_sync_enabled",
    "wallpaper_restore_on_exit", "wallpaper_owner_instance_id",
    "ai_enabled", "ai_provider_id", "ai_base_url", "ai_model",
)
MIN_SCALE_PERCENT = 50
MAX_SCALE_PERCENT = 300
VALID_SCALES = frozenset(range(MIN_SCALE_PERCENT, MAX_SCALE_PERCENT + 1))
VALID_SPEEDS = frozenset({"slow", "normal", "fast"})
VALID_WANDER_INTENSITIES = frozenset({"quiet", "standard", "active"})
VALID_GAZE_MODES = frozenset({"active", "always"})
VALID_EFFECTS_QUALITIES = frozenset({"full", "simplified"})
VALID_VIDEO_DECODE_MODES = frozenset({"auto", "webp_only"})
VALID_UI_THEMES = frozenset({"system", "dark", "light"})
VALID_FORM_SWITCH_MODES = frozenset({"instant", "transition"})
VALID_FORM_MUSIC_MODES = frozenset({"action_audio", "music_library"})


def clamp_scale_percent(value: int) -> int:
    return min(MAX_SCALE_PERCENT, max(MIN_SCALE_PERCENT, value))


def is_valid_instance_id(value: object) -> bool:
    return isinstance(value, str) and (value == MAIN_INSTANCE_ID or _INSTANCE_ID.fullmatch(value) is not None)


class Logger(Protocol):
    def warning(self, message: str, *args: object) -> None: ...


class _SchemaVersionError(ValueError):
    """Settings version metadata with a safe diagnostic."""


class SettingsConflictError(OSError):
    """Settings file changed on disk during an in-flight save."""


@dataclass(frozen=True)
class PetOverrides:
    form_weights: dict[str, int] = field(default_factory=dict)
    action_weights: dict[str, int] = field(default_factory=dict)
    muted_actions: frozenset[str] = frozenset()

    @property
    def count(self) -> int:
        return len(self.form_weights) + len(self.action_weights) + len(self.muted_actions)

    def normalized(self, catalog: TuningCatalog | None = None, *, incomplete_addons: bool = False) -> PetOverrides:
        forms = _clamped_weights(self.form_weights)
        actions = _clamped_weights(self.action_weights)
        muted = frozenset(key for key in self.muted_actions if is_valid_pet_id(key))
        if catalog is None:
            return PetOverrides(forms, actions, muted)

        forms = {key: value for key, value in forms.items()
                 if key in catalog.form_defaults and value != catalog.form_defaults[key]}
        if not any(forms.get(key, value) for key, value in catalog.form_defaults.items()):
            forms.clear()
        if incomplete_addons:
            # The base catalog cannot tell which missing actions were uninstalled.
            return PetOverrides(forms, actions, muted)
        actions = {key: value for key, value in actions.items()
                   if key in catalog.action_defaults and not catalog.action_matches_default(key, value)}
        return PetOverrides(forms, actions, muted & catalog.mute_ids)


def _clamped_weights(weights: Mapping[str, int]) -> dict[str, int]:
    return {key: min(100, max(0, weight)) for key, weight in weights.items()
            if is_valid_pet_id(key) and type(weight) is int}


@dataclass(frozen=True)
class InstanceSettings:
    """Persisted placement and presentation for one pet instance."""

    instance_id: str
    pet_id: str
    screen_name: str = ""
    relative_x: float = 0.85
    relative_y: float = 0.75
    scale_percent: int = 100
    form_id: str = ""
    pinned_wallpaper: str = ""

    def __post_init__(self) -> None:
        if not is_valid_instance_id(self.instance_id):
            raise ValueError(f"invalid pet instance ID: {self.instance_id!r}")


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
    scale_percent: int = InstanceSettings.scale_percent
    animation_speed: str = "normal"
    movement_speed: str = "normal"
    effects_quality: str = "full"
    screen_name: str = InstanceSettings.screen_name
    relative_x: float = InstanceSettings.relative_x
    relative_y: float = InstanceSettings.relative_y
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
    confirmed_large_install_roots: frozenset[str] = frozenset()
    active_instances: tuple[str, ...] = (MAIN_INSTANCE_ID,)
    primary_instance_id: str = MAIN_INSTANCE_ID
    instances: dict[str, InstanceSettings] = field(default_factory=dict)
    wallpaper_sync_enabled: bool = False
    wallpaper_restore_on_exit: bool = False
    wallpaper_owner_instance_id: str = ""
    wallpaper_bindings: dict[str, str] = field(default_factory=dict)
    ai_enabled: bool = False
    ai_provider_id: str = "openai"
    ai_base_url: str = "https://api.openai.com/v1"
    ai_model: str = "gpt-4o-mini"
    ai_persona_overrides: dict[str, PetPersonaDefinition] = field(default_factory=dict, repr=False)
    video_decode_mode: str = "auto"
    _primary_projection: InstanceSettings | None = field(default=None, repr=False, compare=False)

    def __post_init__(self) -> None:
        records = {
            instance_id: instance for instance_id, instance in self.instances.items()
            if is_valid_instance_id(instance_id) and isinstance(instance, InstanceSettings)
            and instance.instance_id == instance_id
        }
        active = tuple(dict.fromkeys(
            instance_id for instance_id in self.active_instances
            if is_valid_instance_id(instance_id) and instance_id in records
        ))
        fallback = InstanceSettings(MAIN_INSTANCE_ID, DEFAULT_PET_ID)
        primary_id = ""
        primary = fallback
        legacy_values = {name: getattr(self, name) for name in _LEGACY_INSTANCE_FIELDS}
        if active:
            primary_id = self.primary_instance_id if self.primary_instance_id in active else active[0]
            primary = records[primary_id]
            # dataclasses.replace supplies the old projection even for a record-only update.
            # Copy only fields the caller changed relative to that projection.
            previous = self._primary_projection
            if previous is not None:
                changes = {}
                for name, value in legacy_values.items():
                    old_value = getattr(previous, name)
                    if value is not old_value and value != old_value:
                        changes[name] = value
                if changes:
                    primary = replace(primary, **changes)
        elif self.active_instances:
            primary_id = MAIN_INSTANCE_ID
            active = (primary_id,)
            primary = records.get(primary_id, fallback)
            if self._primary_projection is None and not self.instances and self.active_instances == active:
                primary = replace(primary, **legacy_values)

        if primary_id:
            records[primary_id] = primary
        ordered_records = {instance_id: records[instance_id] for instance_id in active}
        object.__setattr__(self, "instances", ordered_records | records)
        object.__setattr__(self, "active_instances", active)
        object.__setattr__(self, "primary_instance_id", primary_id)
        object.__setattr__(self, "_primary_projection", primary)
        for name in _LEGACY_INSTANCE_FIELDS:
            object.__setattr__(self, name, getattr(primary, name))

    def overrides_for(self, pet_id: str) -> PetOverrides:
        return self.pet_overrides.get(pet_id, PetOverrides())

    def validated_overrides(self, snapshot: PetRegistrySnapshot) -> dict[str, PetOverrides]:
        result = {}
        for pet_id, overrides in self.pet_overrides.items():
            if not is_valid_pet_id(pet_id) or not isinstance(overrides, PetOverrides):
                continue
            pet = snapshot.by_id(pet_id)
            if pet is not None and pet.pet_id == pet_id:
                tuning = overrides.normalized(
                    TuningCatalog(pet), incomplete_addons=pet_id in snapshot.incomplete_addon_pet_ids,
                )
            elif (not snapshot.scan_complete or pet_id in snapshot.unavailable_pet_ids
                  or (pet is None and pet_id.lower() in snapshot.unavailable_pet_ids)):
                # A temporary read failure can hide a pack without uninstalling it.
                tuning = overrides.normalized()
            else:
                continue
            if tuning.count:
                result[pet_id] = tuning
        return result


def validate_ai_settings(provider_id: str, base_url: str, model: str) -> None:
    """Only credential-free endpoint and model identifiers belong in the INI."""
    if (not isinstance(provider_id, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_.-]{0,63}", provider_id)
            or not isinstance(base_url, str) or not 1 <= len(base_url) <= 2048
            or not isinstance(model, str) or not 1 <= len(model) <= 256
            or not model.isprintable() or not model.strip()
            or any(redact_sensitive_text(v) != v for v in (provider_id, base_url, model))):
        raise ValueError("Invalid AI configuration.")
    try:
        validate_base_url(base_url)
    except LLMProviderError:
        raise ValueError("Invalid AI endpoint.") from None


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
        self.writer: SettingsWriter | None = None
        self._pet_snapshot: PetRegistrySnapshot | None = None
        self._install_commit: tuple[str, Callable[[str], Event | None]] | None = None
        self._install_retirements: dict[str, Event] = {}
        self.save_generation = 0

    def drain(self) -> None:
        if self.writer is not None:
            self.writer.drain()

    @property
    def pet_snapshot(self) -> PetRegistrySnapshot | None:
        return self._pet_snapshot

    @pet_snapshot.setter
    def pet_snapshot(self, snapshot: PetRegistrySnapshot | None) -> None:
        self.drain()
        self._pet_snapshot = snapshot

    def detached(self) -> SettingsStore:
        """Capture the current immutable registry and thread-safe retirement events."""
        if self._install_commit is not None:
            raise RuntimeError("An install receipt requires a synchronous settings save")
        copy = SettingsStore(self.path, self._logger)
        copy.pet_snapshot = self.pet_snapshot
        copy._install_retirements = self._install_retirements.copy()
        return copy

    def accept_commit(self, copy: SettingsStore) -> None:
        # No install can interleave with an outstanding ordinary save.
        self.save_generation += copy.save_generation
        for key in self._install_retirements.keys() - copy._install_retirements.keys():
            del self._install_retirements[key]

    def log_post_commit_error(self, error: Exception) -> None:
        self._logger.warning("Settings were saved before a post-commit operation failed (%s)", type(error).__name__)

    @contextmanager
    def using_pet_snapshot(self, snapshot: PetRegistrySnapshot) -> Iterator[None]:
        previous = self.pet_snapshot
        self.pet_snapshot = snapshot
        try:
            yield
        finally:
            self.pet_snapshot = previous

    @contextmanager
    def committing_install(self, transaction_id: str, prepare: Callable[[str], Event | None]) -> Iterator[None]:
        """Bind the receipt and its rollback journal to this INI replacement."""
        if not valid_install_transaction_id(transaction_id):
            raise ValueError("Invalid pack install transaction ID")
        self.drain()
        previous = self._install_commit
        self._install_commit = transaction_id, prepare
        try:
            yield
        finally:
            self._install_commit = previous

    def read_install_state(self, *, require_readable: bool = False) -> InstallSettingsState | None:
        """Read the exact settings commit evidence without loading pet resources."""
        self.drain()
        try:
            state, _ = self._parse_install_state(self._read_for_commit())
            return state
        except OSError:
            if require_readable:
                raise
            return None

    def _read_for_commit(self) -> bytes | None:
        try:
            with self.path.open("rb") as stream:
                raw = stream.read(2 * 1024 * 1024 + 1)
        except FileNotFoundError:
            return None
        except OSError as error:
            raise OSError("无法确认当前设置文件的资源包安装事务。") from error
        if len(raw) > 2 * 1024 * 1024:
            raise OSError("设置文件过大，无法确认当前设置文件的资源包安装事务。")
        return raw

    def _parse_install_state(
        self, raw: bytes | None, *, for_save: bool = False,
    ) -> tuple[InstallSettingsState | None, bool]:
        """Read install evidence and independently detect malformed wallpaper bindings."""
        if raw is None:
            return InstallSettingsState("", ""), False
        parser = configparser.ConfigParser(interpolation=None)
        try:
            lines, _, damaged_bindings = self._split_wallpaper_bindings(raw.decode("utf-8").splitlines(True))
            parser.read_file(lines)
            section = parser["settings"]
            version = self._read_schema_version(section)
            if for_save and version > CURRENT_SCHEMA_VERSION:
                raise OSError("设置文件来自更新版本，已保留原件。请使用新版程序保存。")
            if not 0 <= version <= CURRENT_SCHEMA_VERSION:
                return None, damaged_bindings
            transaction_id = section.get("pack_install_transaction", "")
            previous_ids = section.get("pack_install_previous_transactions", "")
        except (KeyError, UnicodeError, ValueError, configparser.Error):
            return None, False
        previous_transaction_ids = frozenset(previous_ids.split(",")) if previous_ids else frozenset()
        if (transaction_id and not valid_install_transaction_id(transaction_id)
                or not all(valid_install_transaction_id(value) for value in previous_transaction_ids)):
            return None, damaged_bindings
        state = InstallSettingsState(transaction_id, hashlib.sha256(raw).hexdigest(), previous_transaction_ids)
        return state, damaged_bindings

    def _preserve_damaged(self, raw: bytes) -> None:
        # Even an incomplete INI can contain a newer schema or installation proof.
        # Never turn either into an ordinary legacy repair.
        text = raw.decode("utf-8-sig", errors="replace")
        for match in re.finditer(r"(?im)^[ \t]*schema_version[ \t]*[=:][ \t]*\+?(\d[\d_]*)", text):
            digits = match[1].replace("_", "")
            if len(digits) > 10 or int(digits) > CURRENT_SCHEMA_VERSION:
                raise OSError("设置文件来自更新版本，已保留原件。请使用新版程序保存。")
        if re.search(r"(?im)^[ \t]*pack_install_(?:transaction|previous_transactions)\b", text):
            raise OSError("无法确认当前设置文件的资源包安装事务。")
        self._backup_damaged_settings(raw)

    def _backup_damaged_settings(self, raw: bytes) -> None:
        with NamedTemporaryFile(dir=self.path.parent, prefix=f"{self.path.name}.damaged-",
                                suffix=".bak", delete=False) as backup:
            backup.write(raw)
            backup.flush()
            os.fsync(backup.fileno())
        path = Path(backup.name)
        if path.read_bytes() != raw:
            raise OSError("损坏设置文件的备份校验失败，已保留原件。")
        self._logger.warning("Preserved damaged settings in %s", path)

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
        self.drain()
        if not self.path.exists():
            return AppSettings()

        parser = configparser.ConfigParser(interpolation=None)
        try:
            lines, bindings, _ = self._split_wallpaper_bindings(self.path.read_text(encoding="utf-8").splitlines(True))
            try:
                parser.read_file(lines)
            except configparser.Error:
                recovered = self._recover_instance_sections(lines)
                if recovered is None:
                    raise
                parser = recovered
            if "settings" not in parser:
                raise ValueError("missing [settings] section")
            schema_version = self._read_schema_version(parser["settings"])
            if schema_version > CURRENT_SCHEMA_VERSION:
                raise _SchemaVersionError("unsupported schema version")
            if schema_version < 0:
                raise _SchemaVersionError("invalid schema version")
            settings = self._load_known_schema(parser, schema_version, defer_pet_validation)
            return replace(settings, wallpaper_bindings=bindings)
        except (OSError, UnicodeError, configparser.Error, ValueError) as error:
            # ConfigParser errors can include a complete line of user input.
            reason = str(error) if isinstance(error, _SchemaVersionError) else type(error).__name__
            self._logger.warning("Could not load settings from %s (%s)", self.path, reason)
            return AppSettings()

    @staticmethod
    def _split_wallpaper_bindings(lines: list[str]) -> tuple[list[str], dict[str, str], bool]:
        # Binding IDs preserve case (e.g. whiteForm) and use ':' inside the key.
        # All existing INI sections retain their case-insensitive keys and delimiters.
        settings_lines, binding_lines = [], []
        for name, start, end in SettingsStore._section_spans(lines):
            target = binding_lines if name == "wallpaper.bindings" else settings_lines
            target.extend(lines[start:end])
        if not binding_lines:
            return settings_lines, {}, False
        parser = configparser.ConfigParser(delimiters=("=",), interpolation=None)
        parser.optionxform = str
        try:
            parser.read_file(binding_lines)
        except configparser.Error:
            return settings_lines, {}, True
        section = parser["wallpaper.bindings"]
        valid = SettingsStore._valid_wallpaper_bindings(section)
        return settings_lines, valid, len(valid) != len(section)

    @staticmethod
    def _valid_wallpaper_bindings(bindings: Mapping[str, str]) -> dict[str, str]:
        result = {}
        for key, value in bindings.items():
            parts = key.split(":")
            path = SettingsStore._normalize_storage_dir(value)
            if len(parts) <= 2 and all(is_valid_pet_id(part) for part in parts) and path:
                result[key] = path
        return result

    @staticmethod
    def _section_spans(lines: list[str]) -> list[tuple[str, int, int]]:
        sections = [("", 0)]
        option_indent = None
        for index, line in enumerate(lines):
            value = line.strip()
            if not value or value.startswith(("#", ";")):
                continue
            indent = len(line) - len(line.lstrip())
            if option_indent is not None and indent > option_indent:
                # An indented option continuation may look like a section heading.
                continue
            header = configparser.ConfigParser.SECTCRE.match(value)
            if header:
                sections.append((header.group("header"), index))
                option_indent = None
            elif option := configparser.ConfigParser.OPTCRE.match(value):
                option_indent = indent if option.group("option").rstrip() else None
            elif option_indent is not None:
                option_indent = indent

        ends = [start for _, start in sections[1:]] + [len(lines)]
        return [(name, start, end) for (name, start), end in zip(sections, ends, strict=True)]

    def _recover_instance_sections(self, lines: list[str]) -> configparser.ConfigParser | None:
        """Retry v11 INI parsing with malformed or duplicate instance sections omitted."""
        sections = self._section_spans(lines)
        counts = Counter(name for name, _, _ in sections)
        retained = []
        for name, start, end in sections:
            chunk = "".join(lines[start:end])
            # Keep a valid header from becoming a continuation after removing the preceding stanza.
            if name:
                chunk = chunk.lstrip()
            if name.startswith("instance."):
                if counts[name] > 1:
                    continue
                try:
                    configparser.ConfigParser(interpolation=None).read_string(chunk)
                except configparser.Error:
                    continue
            retained.append(chunk)
        if len(retained) == len(sections):
            return None

        parser = configparser.ConfigParser(interpolation=None)
        try:
            parser.read_string("".join(retained), source=str(self.path))
            if "settings" in parser and self._read_schema_version(parser["settings"]) == CURRENT_SCHEMA_VERSION:
                return parser
        except (configparser.Error, ValueError):
            pass
        return None

    def save(self, settings: AppSettings, *, deferred: bool = False) -> None:
        if deferred and self.writer is not None and self._install_commit is None:
            self.writer.submit(settings)
            return
        self.drain()
        normalized = self._normalize(settings)
        parser = configparser.ConfigParser(interpolation=None)
        global_values = {name: str(getattr(normalized, name)) for name in _GLOBAL_SETTING_FIELDS}
        original = self._read_for_commit()
        previous_settings, damaged_bindings = self._parse_install_state(original, for_save=True)
        install_commit = self._install_commit
        previous_id = previous_settings.transaction_id if previous_settings is not None else ""
        previous_ids = previous_settings.previous_transaction_ids | {previous_id} if previous_settings else frozenset()
        retired_ids = {key for key, event in self._install_retirements.items() if event.is_set()}
        pending_ids = self._install_retirements.keys() - retired_ids
        if (install_commit is not None and previous_settings is None) or not pending_ids <= previous_ids:
            raise OSError("无法确认当前设置文件的资源包安装事务。")
        if previous_settings is None:
            assert original is not None
            self._preserve_damaged(original)
        elif damaged_bindings:
            assert original is not None
            # Valid install evidence remains usable even when another section
            # needs repair. Back up the original INI before preparing a commit.
            self._backup_damaged_settings(original)
        install_id = install_commit[0] if install_commit is not None else previous_id
        if install_id:
            global_values["pack_install_transaction"] = install_id
        # Keep proofs until journal cleanup has positively acknowledged
        # retirement. Proofs from a previous process remain conservative.
        retained_ids = previous_ids - retired_ids - {install_id, ""}
        if retained_ids:
            global_values["pack_install_previous_transactions"] = ",".join(sorted(retained_ids))
        if normalized.confirmed_large_install_roots:
            global_values["confirmed_large_install_roots"] = json.dumps(
                sorted(normalized.confirmed_large_install_roots), ensure_ascii=False,
            )
        parser["settings"] = global_values | {
            "active_instances": ",".join(normalized.active_instances),
            "primary_instance_id": normalized.primary_instance_id,
            "hd_pack_pets": ",".join(sorted(normalized.hd_pack_pets)),
            "uhd_pack_pets": ",".join(sorted(normalized.uhd_pack_pets)),
        }
        for instance_id, instance in normalized.instances.items():
            parser[f"instance.{instance_id}"] = {
                "pet_id": instance.pet_id,
                "screen_name": instance.screen_name,
                "relative_x": str(instance.relative_x),
                "relative_y": str(instance.relative_y),
                "scale_percent": str(instance.scale_percent),
                "form_id": instance.form_id,
                "pinned_wallpaper": instance.pinned_wallpaper,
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

        for pet_id, persona in normalized.ai_persona_overrides.items():
            if not is_valid_pet_id(pet_id) or not isinstance(persona, PetPersonaDefinition):
                continue
            document = json.dumps(persona.to_dict(), ensure_ascii=False)
            if redact_sensitive_text(document) == document and redact_sensitive_text(pet_id) == pet_id:
                parser[f"persona.{pet_id}"] = {"definition": document}

        if normalized.wallpaper_bindings:
            parser.optionxform = str
            parser["wallpaper.bindings"] = normalized.wallpaper_bindings

        self.path.parent.mkdir(parents=True, exist_ok=True)
        temporary_path = None
        retirement = None
        try:
            with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=self.path.parent,
                                    prefix=f"{self.path.name}.", suffix=".tmp", delete=False) as settings_file:
                temporary_path = Path(settings_file.name)
                parser.write(settings_file)
                settings_file.flush()
                os.fsync(settings_file.fileno())
            if install_commit is not None and previous_settings is not None:
                retirement = install_commit[1](previous_settings.digest)
            if self._read_for_commit() != original:
                raise SettingsConflictError("保存期间设置文件已变化，已保留原件。")
            expected = temporary_path.stat()
            try:
                _pack_archive_io.durable_pack_replace(temporary_path, self.path)
            except OSError as error:
                # A storage wrapper can fail after the rename. The exact file
                # identity distinguishes a committed replacement from a failed one.
                try:
                    actual = self.path.stat()
                except OSError:
                    raise error from None
                if not expected.st_ino or temporary_path.exists() or not os.path.samestat(expected, actual):
                    raise
                self._logger.warning("Settings replacement completed despite a storage error")
            if retirement is not None:
                self._install_retirements[install_id] = retirement
            for key in self._install_retirements.keys() - retained_ids - {install_id}:
                del self._install_retirements[key]
            self.save_generation += 1
            if self.writer is not None:
                self.writer.reconciled()
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)

    def _load_known_schema(
        self, parser: configparser.ConfigParser, schema_version: int, defer_pet_validation: bool
    ) -> AppSettings:
        """Overlay older schemas' known values on current defaults."""
        defaults = AppSettings()
        section = parser["settings"]
        values = {}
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
        mode = section.get("video_decode_mode", defaults.video_decode_mode).strip().lower()
        values["video_decode_mode"] = mode if mode in VALID_VIDEO_DECODE_MODES else defaults.video_decode_mode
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
        try:
            confirmed_roots = json.loads(section.get("confirmed_large_install_roots", "[]"))
        except (ValueError, RecursionError):
            confirmed_roots = []
        if isinstance(confirmed_roots, list):
            values["confirmed_large_install_roots"] = frozenset(
                root for value in confirmed_roots if (root := SettingsStore._normalize_storage_dir(value))
            )
        for key in ("wallpaper_sync_enabled", "wallpaper_restore_on_exit"):
            values[key] = self._read_bool(section, key, False)
        owner_id = section.get("wallpaper_owner_instance_id", "").strip()
        values["wallpaper_owner_instance_id"] = owner_id if is_valid_instance_id(owner_id) else ""
        ai_fields = {key: section.get(key, getattr(defaults, key))
                     for key in ("ai_provider_id", "ai_base_url", "ai_model")}
        try:
            validate_ai_settings(ai_fields["ai_provider_id"], ai_fields["ai_base_url"], ai_fields["ai_model"])
        except ValueError:
            pass  # Recover with AI disabled, preserving the other settings.
        else:
            values.update(ai_fields, ai_enabled=self._read_bool(section, "ai_enabled", False))
        personas = {}
        for name in parser.sections():
            if name.startswith("persona.") and is_valid_pet_id(pet_id := name[8:]):
                document = parser[name].get("definition", "")
                if len(document) <= 65536:
                    try:
                        personas[pet_id] = parse_persona(json.loads(document))
                    except (ValueError, RecursionError):
                        pass
        values["ai_persona_overrides"] = personas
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
        if schema_version <= 10:
            legacy = self._read_instance(section, MAIN_INSTANCE_ID, legacy=True)
            values["instances"] = {MAIN_INSTANCE_ID: legacy}
        else:
            # A blank list records that the user closed every instance.
            raw_active = section.get("active_instances", MAIN_INSTANCE_ID)
            values["active_instances"] = tuple(item.strip() for item in raw_active.split(",")) if raw_active else ()
            values["primary_instance_id"] = section.get("primary_instance_id", "").strip()
            values["instances"] = {
                instance_id: instance
                for name in parser.sections()
                if name.startswith("instance.") and is_valid_instance_id(instance_id := name[9:])
                if (instance := self._read_instance(parser[name], instance_id)) is not None
            }
        loaded = AppSettings(**values, pet_overrides=overrides)
        if defer_pet_validation:
            return loaded
        return replace(loaded, pet_overrides=self._validated_overrides(loaded))

    def _read_instance(
        self, section: configparser.SectionProxy, instance_id: str, *, legacy: bool = False
    ) -> InstanceSettings | None:
        pet_id = self._normalize_asset_key(section.get("pet_id", ""))
        if not pet_id:
            if not legacy:
                return None
            pet_id = DEFAULT_PET_ID
        defaults = InstanceSettings(instance_id, pet_id)
        scale = self._read_int(section, "scale_percent", defaults.scale_percent)
        return InstanceSettings(
            instance_id,
            pet_id,
            screen_name=section.get("screen_name", defaults.screen_name),
            relative_x=self._clamp(self._read_float(section, "relative_x", defaults.relative_x), defaults.relative_x),
            relative_y=self._clamp(self._read_float(section, "relative_y", defaults.relative_y), defaults.relative_y),
            scale_percent=scale if scale in VALID_SCALES else defaults.scale_percent,
            form_id="" if legacy else self._normalize_asset_key(section.get("form_id", "")),
            pinned_wallpaper="" if legacy else self._normalize_asset_key(section.get("pinned_wallpaper", "")),
        )

    @staticmethod
    def _read_schema_version(section: configparser.SectionProxy) -> int:
        """Read a present schema marker strictly; absent markers predate versioning."""
        if "schema_version" not in section:
            return 0
        try:
            return int(section["schema_version"])
        except ValueError:
            raise _SchemaVersionError("malformed schema version") from None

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
        validate_ai_settings(settings.ai_provider_id, settings.ai_base_url, settings.ai_model)
        return replace(
            settings,
            schema_version=CURRENT_SCHEMA_VERSION,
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
            video_decode_mode=(
                settings.video_decode_mode
                if settings.video_decode_mode in VALID_VIDEO_DECODE_MODES else AppSettings.video_decode_mode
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
            hd_pack_pets=valid_pets(settings.hd_pack_pets) - uhd_pets,
            uhd_pack_pets=uhd_pets,
            pack_storage_dir=SettingsStore._normalize_storage_dir(settings.pack_storage_dir),
            confirmed_large_install_roots=frozenset(
                root for value in settings.confirmed_large_install_roots
                if (root := SettingsStore._normalize_storage_dir(value))
            ),
            wallpaper_bindings=SettingsStore._valid_wallpaper_bindings(settings.wallpaper_bindings),
            instances={instance_id: SettingsStore.normalize_instance(instance)
                       for instance_id, instance in settings.instances.items()},
        )

    @staticmethod
    def normalize_instance(instance: InstanceSettings) -> InstanceSettings:
        scale = instance.scale_percent
        return replace(
            instance,
            pet_id=SettingsStore._normalize_asset_key(instance.pet_id) or DEFAULT_PET_ID,
            screen_name=str(instance.screen_name),
            relative_x=SettingsStore._clamp(float(instance.relative_x), InstanceSettings.relative_x),
            relative_y=SettingsStore._clamp(float(instance.relative_y), InstanceSettings.relative_y),
            scale_percent=scale if type(scale) is int and scale in VALID_SCALES else InstanceSettings.scale_percent,
            form_id=SettingsStore._normalize_asset_key(instance.form_id),
            pinned_wallpaper=SettingsStore._normalize_asset_key(instance.pinned_wallpaper),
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
    def _normalize_asset_key(value: object) -> str:
        normalized = value.strip() if isinstance(value, str) else ""
        return normalized if is_valid_pet_id(normalized) else ""

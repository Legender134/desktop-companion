"""Optional per-pet addon pack loader (e.g. 16:9 widescreen spell domain packs).

An addon pack lives under ``<storage_root>/addon-packs/<pet_id>/<addon_id>/``
and contains ``addon.json`` alongside its own WebP atlas/strip files and
optional action WAV audio files.  When installed, :func:`apply_installed_addons`
overlays the addon's atlases, actions, form interaction bindings, sequences,
and optional voice action bindings onto the base :class:`PetDefinition` in
memory without duplicating or mutating base pack files.
"""

from __future__ import annotations

from dataclasses import replace
import json
import logging
from pathlib import Path
import re

from ._pet_manifest import _parse_actions, _parse_atlases, _parse_sequences, _validate_references
from ._pet_pack_files import (
    _MAX_ATLASES,
    _MAX_MANIFEST_BYTES,
    _is_int_between,
    _is_number_between,
)
from .models import PetActionDefinition, PetDefinition, PetFormDefinition, PetStateActionChoice
from .voice_pack import VoicePackDefinition

_LOGGER = logging.getLogger(__name__)
ADDON_MANIFEST_NAME = "addon.json"
_ADDON_ID_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_ALLOWED_ADDON_FIELDS = frozenset({
    "schemaVersion",
    "petId",
    "addonId",
    "displayName",
    "description",
    "category",
    "version",
    "pixelRatio",
    "atlases",
    "actions",
    "formAdditions",
    "transformationAdditions",
    "sequences",
    "voiceActionBindings",
})


def is_valid_addon_id(value: object) -> bool:
    return isinstance(value, str) and _ADDON_ID_RE.fullmatch(value) is not None


def read_addon_metadata(addon_dir: Path) -> dict[str, object]:
    """Read and minimally validate ``addon.json`` metadata for UI/inventory display."""
    manifest_path = addon_dir / ADDON_MANIFEST_NAME
    if not manifest_path.is_file() or manifest_path.is_symlink():
        raise ValueError("addon.json is missing or invalid")
    size = manifest_path.stat().st_size
    if size <= 0 or size > _MAX_MANIFEST_BYTES:
        raise ValueError("addon.json size is out of bounds")
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError("addon.json root must be an object")
    unknown = set(raw) - _ALLOWED_ADDON_FIELDS
    if unknown:
        raise ValueError(f"addon.json contains unknown fields: {', '.join(sorted(unknown))}")
    if not _is_int_between(raw.get("schemaVersion"), 1, 1):
        raise ValueError("addon.json schemaVersion must be 1")
    pet_id = raw.get("petId")
    addon_id = raw.get("addonId")
    if not isinstance(pet_id, str) or not pet_id.strip():
        raise ValueError("addon.json petId must be a non-empty string")
    if not is_valid_addon_id(addon_id):
        raise ValueError(f"invalid addonId: {addon_id!r}")
    display_name = raw.get("displayName")
    if not isinstance(display_name, str) or not display_name.strip():
        raise ValueError("addon.json displayName must be a non-empty string")
    return raw


def discover_pet_addon_dirs(addon_root: Path | None, pet_id: str) -> tuple[Path, ...]:
    """List installed valid addon directories for ``pet_id`` in deterministic order."""
    if addon_root is None:
        return ()
    pet_addons_dir = addon_root / pet_id
    try:
        if not pet_addons_dir.is_dir() or pet_addons_dir.is_symlink():
            return ()
        entries = sorted(pet_addons_dir.iterdir(), key=lambda p: p.name.lower())
    except OSError:
        return ()
    valid: list[Path] = []
    for entry in entries:
        if entry.name.startswith(".") or not is_valid_addon_id(entry.name):
            continue
        try:
            if entry.is_dir() and not entry.is_symlink() and (entry / ADDON_MANIFEST_NAME).is_file():
                valid.append(entry)
        except OSError:
            continue
    return tuple(valid)


def _rescale_addon_actions(
    actions: tuple[PetActionDefinition, ...],
    ratio: float,
) -> tuple[PetActionDefinition, ...]:
    """Keep logical size consistent if addon pixelRatio differs from base pet pixelRatio."""
    if ratio == 1.0:
        return actions
    adjusted: list[PetActionDefinition] = []
    for act in actions:
        layers = tuple(
            replace(
                layer,
                scale_percent=max(10, round(layer.scale_percent * ratio)),
                offset_x=round(layer.offset_x * ratio),
                offset_y=round(layer.offset_y * ratio),
            )
            for layer in act.layers
        )
        adjusted.append(replace(act, layers=layers))
    return tuple(adjusted)


def _merge_voice_bindings(
    voice_pack: VoicePackDefinition | None,
    bindings: object,
    valid_actions: set[str],
) -> VoicePackDefinition | None:
    if voice_pack is None or not bindings:
        return voice_pack
    if not isinstance(bindings, dict):
        raise ValueError("addon.json voiceActionBindings must be an object")
    normalized: dict[str, tuple[str, ...]] = {}
    for clip_id, raw_actions in bindings.items():
        if not isinstance(clip_id, str) or not isinstance(raw_actions, list):
            raise ValueError("addon.json voiceActionBindings entries must map clip_id -> list[str]")
        extra: list[str] = []
        for ak in raw_actions:
            if not isinstance(ak, str) or ak not in valid_actions:
                raise ValueError(f"addon.json voiceActionBindings[{clip_id!r}] references unknown action {ak!r}")
            extra.append(ak)
        normalized[clip_id] = tuple(extra)

    changed = False
    new_clips = []
    for clip in voice_pack.clips:
        extra = normalized.get(clip.id)
        if extra:
            merged_actions = tuple(dict.fromkeys((*clip.actions, *extra)))
            if merged_actions != clip.actions:
                clip = replace(clip, actions=merged_actions)
                changed = True
        new_clips.append(clip)
    if not changed:
        return voice_pack
    return replace(voice_pack, clips=tuple(new_clips))


def apply_addon_pack(base_def: PetDefinition, addon_dir: Path) -> PetDefinition:
    """Validate and merge one addon directory onto ``base_def``."""
    raw = read_addon_metadata(addon_dir)
    pet_id = str(raw["petId"])
    addon_id = str(raw["addonId"])
    if pet_id != base_def.pet_id:
        raise ValueError(f"addon {addon_id!r} targets {pet_id!r}, not {base_def.pet_id!r}")
    if addon_id in base_def.installed_addons:
        return base_def

    addon_pixel_ratio = raw.get("pixelRatio", base_def.pixel_ratio)
    if not _is_number_between(addon_pixel_ratio, 1.0, 4.0):
        raise ValueError("addon.json pixelRatio must be between 1 and 4")

    addon_atlases = _parse_atlases(raw.get("atlases"), addon_dir)
    base_atlas_keys = {a.key for a in base_def.atlases}
    dup_atlases = base_atlas_keys & {a.key for a in addon_atlases}
    if dup_atlases:
        raise ValueError(f"addon {addon_id!r} redefines atlas keys: {sorted(dup_atlases)}")
    merged_atlases = base_def.atlases + addon_atlases
    if len(merged_atlases) > _MAX_ATLASES:
        raise ValueError(f"merged atlases exceed limit of {_MAX_ATLASES}")

    addon_actions = _parse_actions(raw.get("actions"), addon_dir)
    addon_actions = _rescale_addon_actions(addon_actions, base_def.pixel_ratio / float(addon_pixel_ratio))
    base_action_keys = {a.key for a in base_def.actions}
    dup_actions = base_action_keys & {a.key for a in addon_actions}
    if dup_actions:
        raise ValueError(f"addon {addon_id!r} redefines action keys: {sorted(dup_actions)}")

    merged_atlas_keys = {a.key for a in merged_atlases}
    for act in addon_actions:
        for layer in act.layers:
            if layer.atlas_id not in merged_atlas_keys:
                raise ValueError(f"addon action {act.key!r} references unknown atlas {layer.atlas_id!r}")

    merged_actions = base_def.actions + addon_actions
    merged_action_keys = {a.key for a in merged_actions}

    # Merge formAdditions
    raw_form_adds = raw.get("formAdditions") or {}
    if not isinstance(raw_form_adds, dict):
        raise ValueError("addon.json formAdditions must be an object")
    forms_by_key = {f.key: f for f in base_def.forms}
    updated_forms: list[PetFormDefinition] = []
    for form in base_def.forms:
        addition = raw_form_adds.get(form.key)
        if addition is not None:
            if not isinstance(addition, dict):
                raise ValueError(f"addon.json formAdditions.{form.key} must be an object")
            extra_ia = addition.get("interactionActions") or []
            if not isinstance(extra_ia, list):
                raise ValueError(f"addon.json formAdditions.{form.key}.interactionActions must be a list")
            for ak in extra_ia:
                if not isinstance(ak, str) or ak not in merged_action_keys:
                    raise ValueError(f"addon.json formAdditions.{form.key} references unknown action {ak!r}")
            merged_ia = tuple(dict.fromkeys((*form.interaction_actions, *extra_ia)))
            form = replace(form, interaction_actions=merged_ia)
        updated_forms.append(form)
    for unknown_form in set(raw_form_adds) - set(forms_by_key):
        raise ValueError(f"addon.json formAdditions references unknown form {unknown_form!r}")
    merged_forms = tuple(updated_forms)

    # Merge transformationAdditions (extra residentActions for existing transformations)
    raw_trans_adds = raw.get("transformationAdditions") or {}
    if not isinstance(raw_trans_adds, dict):
        raise ValueError("addon.json transformationAdditions must be an object")
    updated_transforms = []
    for tr in base_def.transformations:
        addition = raw_trans_adds.get(tr.key)
        if addition is not None:
            if not isinstance(addition, dict):
                raise ValueError(f"addon.json transformationAdditions.{tr.key} must be an object")
            extra_res = addition.get("residentActions") or []
            if not isinstance(extra_res, list):
                raise ValueError(f"addon.json transformationAdditions.{tr.key}.residentActions must be a list")
            existing_acts = {item.action_id for item in tr.resident_actions}
            new_items = list(tr.resident_actions)
            for item in extra_res:
                if not isinstance(item, dict) or not isinstance(item.get("action"), str):
                    raise ValueError(f"invalid residentActions entry in transformationAdditions.{tr.key}")
                act_key = item["action"]
                weight = int(item.get("weight", 10))
                if act_key not in merged_action_keys:
                    raise ValueError(f"transformationAdditions.{tr.key} references unknown action {act_key!r}")
                if act_key not in existing_acts:
                    new_items.append(PetStateActionChoice(act_key, max(1, weight)))
                    existing_acts.add(act_key)
            tr = replace(tr, resident_actions=tuple(new_items))
        updated_transforms.append(tr)
    merged_transforms = tuple(updated_transforms)

    # Merge sequences (overwrite or append cleanly)
    addon_seqs = _parse_sequences(raw.get("sequences"), merged_forms, merged_actions, base_def.default_form)
    addon_seq_keys = {s.key for s in addon_seqs}
    # Allow addon sequences to enrich/replace a base sequence with the same key (e.g. nascentSoulFinale)
    merged_sequences = tuple(s for s in base_def.sequences if s.key not in addon_seq_keys) + addon_seqs
    _validate_references(
        merged_atlases, merged_actions, merged_forms, base_def.default_form,
        merged_transforms, base_def.cooldown_groups, merged_sequences,
        base_def.icon_atlas or merged_atlases[0].key, base_def.form_transition_effect,
    )

    merged_voice = _merge_voice_bindings(
        base_def.voice_pack,
        raw.get("voiceActionBindings"),
        merged_action_keys,
    )

    return replace(
        base_def,
        atlases=merged_atlases,
        actions=merged_actions,
        forms=merged_forms,
        transformations=merged_transforms,
        sequences=merged_sequences,
        voice_pack=merged_voice,
        installed_addons=(*base_def.installed_addons, addon_id),
    )


def apply_installed_addons(
    base_def: PetDefinition,
    addon_root: Path | None,
    *,
    logger: logging.Logger | None = None,
) -> PetDefinition:
    """Discover and overlay all valid installed addons for ``base_def``."""
    log = logger or _LOGGER
    current = base_def
    for addon_dir in discover_pet_addon_dirs(addon_root, base_def.pet_id):
        try:
            current = apply_addon_pack(current, addon_dir)
        except Exception as error:
            log.warning(
                "Skipping invalid addon pack %s for pet %s: %s",
                addon_dir,
                base_def.pet_id,
                error,
            )
    return current

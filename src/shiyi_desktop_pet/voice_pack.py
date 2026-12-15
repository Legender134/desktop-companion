"""Validate and select on-demand voice clips without decoding audio."""

from __future__ import annotations

from collections import deque
from collections.abc import Mapping
from dataclasses import dataclass, field
import json
from pathlib import Path
import random
import re
from types import MappingProxyType

from ._pet_pack_files import (
    _ACTION_KEY,
    _MAX_AUDIO_BYTES,
    _MAX_MANIFEST_BYTES,
    _PACK_KEY,
    _is_int_between,
    _is_number_between,
)
from .models import ActionRole, PetDefinition


VOICE_MANIFEST_NAME = "voice.json"
_VOICE_ID = re.compile(r"[a-z][A-Za-z0-9_-]{0,63}")
_VOICE_TRIGGER = re.compile(r"(?:hit:)?[a-z][A-Za-z0-9_-]{0,63}")
_MAX_CLIPS = 256
_MAX_DURATION_MS = 1_200_000
DEFAULT_COOLDOWN_MS = 25_000


def voice_clip_filename(clip_id: object) -> str:
    if not _identifier(clip_id, _VOICE_ID):
        raise ValueError("voice.json clip id must be a safe id")
    return f"voice_{clip_id}.wav"


@dataclass(frozen=True, slots=True)
class VoiceClipDefinition:
    id: str
    file: Path
    text: str
    category: str
    duration_ms: int
    speech_start_ms: int = 0
    speech_end_ms: int | None = None
    volume: float = 1.0
    weight: int = 1
    forms: tuple[str, ...] = ()
    actions: tuple[str, ...] = ()
    triggers: tuple[str, ...] = ()
    speaking_action: str | None = None


@dataclass(frozen=True, slots=True)
class VoicePackDefinition:
    manifest_path: Path
    clips: tuple[VoiceClipDefinition, ...]
    cooldown_ms: int = DEFAULT_COOLDOWN_MS
    volume: float = 1.0
    form_actions: Mapping[str, str] = field(default_factory=dict)
    category_actions: Mapping[str, str] = field(default_factory=dict)
    form_category_actions: Mapping[str, Mapping[str, str]] = field(default_factory=dict)

    def __post_init__(self) -> None:
        object.__setattr__(self, "form_actions", MappingProxyType(dict(self.form_actions)))
        object.__setattr__(self, "category_actions", MappingProxyType(dict(self.category_actions)))
        object.__setattr__(self, "form_category_actions", MappingProxyType({
            form: MappingProxyType(dict(actions)) for form, actions in self.form_category_actions.items()
        }))

    @property
    def files(self) -> tuple[Path, ...]:
        return (self.manifest_path, *(clip.file for clip in self.clips))

    @property
    def speaking_action_ids(self) -> frozenset[str]:
        actions = set(self.form_actions.values())
        actions.update(self.category_actions.values())
        actions.update(action for categories in self.form_category_actions.values() for action in categories.values())
        actions.update(clip.speaking_action for clip in self.clips if clip.speaking_action is not None)
        return frozenset(actions)

    def resolve_speaking_action(
        self, clip: VoiceClipDefinition, form_id: str, fallback: str | None = None,
    ) -> str | None:
        return (
            clip.speaking_action
            or self.form_category_actions.get(form_id, {}).get(clip.category)
            or self.category_actions.get(clip.category)
            or self.form_actions.get(form_id)
            or fallback
        )


class VoiceClipSelector:
    """Select weighted lines with context and a bounded recent-text history."""

    def __init__(self, *, rng: random.Random | None = None, history_size: int = 4) -> None:
        self._rng = rng if rng is not None else random.Random()
        self._history: deque[str] = deque(maxlen=max(1, history_size))
        self._manifest_path: Path | None = None

    def select(
        self,
        pack: VoicePackDefinition,
        *,
        form_id: str,
        action_id: str | None = None,
        trigger: str | None = None,
        triggers: tuple[str, ...] = (),
        category: str | None = None,
        clip_id: str | None = None,
    ) -> VoiceClipDefinition | None:
        """Choose one line using the first eligible trigger in ``triggers`` or ``trigger``."""
        if self._manifest_path != pack.manifest_path:
            self._history.clear()
            self._manifest_path = pack.manifest_path
        last_text = self._history[-1] if self._history else None
        candidates = [
            clip for clip in pack.clips
            if (not clip.forms or form_id in clip.forms)
            and (category is None or clip.category == category)
        ]
        preferred_triggers = triggers or ((trigger,) if trigger is not None else ())
        click_fallback = False
        if preferred_triggers:
            for preferred_trigger in preferred_triggers:
                triggered = [
                    clip for clip in candidates
                    if preferred_trigger in clip.triggers
                    and (action_id is None or not clip.actions or action_id in clip.actions)
                ]
                if clip_id is not None:
                    triggered = [clip for clip in triggered if clip.id == clip_id]
                elif preferred_trigger == "click":
                    triggered = [clip for clip in triggered if clip.weight > 0 and clip.text != last_text]
                else:
                    triggered = [clip for clip in triggered if clip.weight > 0]
                if triggered:
                    candidates = triggered
                    break
            else:
                if clip_id is None and "click" in preferred_triggers:
                    click_fallback = True
                else:
                    candidates = []
        if clip_id is not None:
            chosen = next((clip for clip in candidates if clip.id == clip_id), None)
        else:
            candidates = [clip for clip in candidates if clip.weight > 0]
            matching_texts = {
                clip.text for clip in candidates
                if click_fallback and "interaction" in clip.triggers and action_id in clip.actions
            }
            if last_text is not None:
                candidates = [clip for clip in candidates if clip.text != last_text] or candidates
            if action_id is not None and not click_fallback:
                candidates = (
                    [clip for clip in candidates if action_id in clip.actions]
                    or [clip for clip in candidates if not clip.actions]
                    or candidates
                )
            fresh = [clip for clip in candidates if clip.text not in self._history]
            candidates = fresh or candidates
            # A matching group larger than recent history can replenish itself indefinitely.
            # After one of those lines, give the full eligible pool a turn.
            if fresh and matching_texts and not (
                last_text in matching_texts and len(matching_texts) > (self._history.maxlen or 0)
            ):
                candidates = [
                    clip for clip in candidates
                    if "interaction" in clip.triggers and action_id in clip.actions
                ] or candidates
            chosen = (
                self._rng.choices(candidates, weights=[clip.weight for clip in candidates])[0]
                if candidates else None
            )

        if chosen is not None:
            self._history.append(chosen.text)
        return chosen


def load_voice_pack(pack_dir: Path, pet_definition: PetDefinition) -> VoicePackDefinition | None:
    """Load the optional sidecar and validate file headers and pet references."""
    return load_voice_pack_for_actions(
        pack_dir,
        forms={form.key for form in pet_definition.forms},
        actions={action.action_id for action in pet_definition.actions},
        finite_interactions={
            action.action_id for action in pet_definition.actions
            if action.role is ActionRole.INTERACTION and action.spec is not None and action.spec.loops is not None
        },
    )


def load_voice_pack_for_actions(
    pack_dir: Path, *, forms: set[str], actions: set[str], finite_interactions: set[str],
) -> VoicePackDefinition | None:
    """Validate the sidecar against IDs available before or after atlas packing."""
    if pack_dir.is_symlink() or pack_dir.is_junction():
        raise ValueError("voice pack directory cannot be a link or junction")
    manifest_path = pack_dir / VOICE_MANIFEST_NAME
    if manifest_path.is_symlink():
        raise ValueError("voice.json cannot be a link")
    if not manifest_path.exists():
        return None
    if not manifest_path.is_file() or not 0 < manifest_path.stat().st_size <= _MAX_MANIFEST_BYTES:
        raise ValueError("voice.json must be a regular file from 1 byte through 1 MiB")
    try:
        raw = json.loads(manifest_path.read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError) as error:
        raise ValueError(f"invalid voice.json: {error}") from error
    document = _object(raw, "voice.json", {"schemaVersion", "clips", "speakingActions", "defaults"})
    if not _is_int_between(document.get("schemaVersion"), 1, 1):
        raise ValueError("voice.json schemaVersion must be 1")

    clips = document.get("clips")
    if not isinstance(clips, list) or not 1 <= len(clips) <= _MAX_CLIPS:
        raise ValueError(f"voice.json.clips must contain 1 through {_MAX_CLIPS} clips")
    parsed_clips = tuple(_parse_clip(entry, pack_dir, forms, actions, finite_interactions) for entry in clips)
    if len({clip.id.casefold() for clip in parsed_clips}) != len(parsed_clips):
        raise ValueError("voice.json.clips must have case-insensitively distinct ids")

    mappings = _object(document.get("speakingActions", {}), "voice.json.speakingActions", {
        "forms", "categories", "formCategories",
    })
    form_actions = _action_mapping(mappings.get("forms", {}), _PACK_KEY, finite_interactions, forms)
    category_actions = _action_mapping(mappings.get("categories", {}), _VOICE_ID, finite_interactions)
    form_categories = mappings.get("formCategories", {})
    if not isinstance(form_categories, dict) or not form_categories.keys() <= forms:
        raise ValueError("voice.json.speakingActions.formCategories must name existing forms")
    form_category_actions = {
        form: _action_mapping(categories, _VOICE_ID, finite_interactions)
        for form, categories in form_categories.items()
    }

    defaults = _object(document.get("defaults", {}), "voice.json.defaults", {"cooldownMs", "volume"})
    cooldown = defaults.get("cooldownMs", DEFAULT_COOLDOWN_MS)
    volume = defaults.get("volume", 1.0)
    if not _is_int_between(cooldown, 0, _MAX_DURATION_MS):
        raise ValueError(f"voice.json.defaults.cooldownMs must be 0 through {_MAX_DURATION_MS}")
    if not _is_number_between(volume, 0.0, 1.0):
        raise ValueError("voice.json.defaults.volume must be a number from 0 to 1")
    return VoicePackDefinition(
        manifest_path, parsed_clips, cooldown, float(volume),
        form_actions, category_actions, form_category_actions,
    )


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"duplicate field {key!r}")
        result[key] = value
    return result


def _object(value: object, name: str, fields: set[str]) -> dict[str, object]:
    if not isinstance(value, dict) or set(value) - fields:
        raise ValueError(f"{name} must be an object with only documented fields")
    return value


def _identifier(value: object, pattern: re.Pattern[str]) -> bool:
    return isinstance(value, str) and pattern.fullmatch(value) is not None


def _identifiers(
    entry: dict[str, object], key: str, pattern: re.Pattern[str], allowed: set[str] | None = None,
) -> tuple[str, ...]:
    values = entry.get(key, [])
    if (
        not isinstance(values, list)
        or len(values) > 128
        or any(not _identifier(item, pattern) or (allowed is not None and item not in allowed) for item in values)
        or len(set(values)) != len(values)
    ):
        raise ValueError(f"voice.json clip.{key} must contain distinct valid ids")
    return tuple(values)


def _action_mapping(
    value: object, pattern: re.Pattern[str], actions: set[str], names: set[str] | None = None,
) -> dict[str, str]:
    if (
        not isinstance(value, dict)
        or len(value) > 128
        or any(
            not _identifier(key, pattern)
            or (names is not None and key not in names)
            or not isinstance(action, str)
            or action not in actions
            for key, action in value.items()
        )
    ):
        raise ValueError("voice.json.speakingActions must map valid ids to finite interaction actions")
    return value


def _parse_clip(
    value: object, folder: Path, forms: set[str], actions: set[str], finite_interactions: set[str],
) -> VoiceClipDefinition:
    clip = _object(value, "voice.json clip", {
        "id", "file", "text", "category", "durationMs", "speechStartMs", "speechEndMs",
        "volume", "weight", "forms", "actions", "triggers", "speakingAction",
    })
    clip_id, category = clip.get("id"), clip.get("category")
    filename = voice_clip_filename(clip_id)
    if not _identifier(category, _VOICE_ID):
        raise ValueError("voice.json clip category must be a safe id")
    if clip.get("file") != filename:
        raise ValueError(f"voice.json clip {clip_id} file must be the bare name {filename}")
    text = clip.get("text")
    if (
        not isinstance(text, str) or not text.strip() or len(text) > 500
        or any(ord(char) < 32 or 127 <= ord(char) <= 159 for char in text)
    ):
        raise ValueError(f"voice.json clip {clip_id} text must contain 1 through 500 printable characters")
    duration = clip.get("durationMs")
    start, end = clip.get("speechStartMs", 0), clip.get("speechEndMs", duration)
    if not _is_int_between(duration, 1, _MAX_DURATION_MS):
        raise ValueError(f"voice.json clip {clip_id} durationMs must be 1 through {_MAX_DURATION_MS}")
    if not (_is_int_between(start, 0, duration - 1) and _is_int_between(end, start + 1, duration)):
        raise ValueError(f"voice.json clip {clip_id} requires 0 <= speechStartMs < speechEndMs <= durationMs")
    volume, weight = clip.get("volume", 1.0), clip.get("weight", 1)
    if not _is_number_between(volume, 0.0, 1.0) or not _is_int_between(weight, 0, 100):
        raise ValueError(f"voice.json clip {clip_id} requires volume 0 through 1 and integer weight 0 through 100")
    speaking = clip.get("speakingAction")
    if "speakingAction" in clip and (not isinstance(speaking, str) or speaking not in finite_interactions):
        raise ValueError(f"voice.json clip {clip_id} speakingAction must reference a finite interaction action")

    audio = folder / filename
    _validate_voice_wav(audio)
    return VoiceClipDefinition(
        clip_id, audio, text.strip(), category, duration, start, end, float(volume), weight,
        _identifiers(clip, "forms", _PACK_KEY, forms),
        _identifiers(clip, "actions", _ACTION_KEY, actions),
        _identifiers(clip, "triggers", _VOICE_TRIGGER),
        speaking,
    )


def _validate_voice_wav(path: Path) -> None:
    if path.is_symlink() or not path.is_file():
        raise ValueError(f"{path.name} must be a regular WAV file and cannot be a link")
    size = path.stat().st_size
    if not 1 <= size <= _MAX_AUDIO_BYTES:
        raise ValueError(f"{path.name} must be 1 byte through 8 MiB")
    with path.open("rb") as source:
        header = source.read(12)
    if (
        header[:4] != b"RIFF" or header[8:] != b"WAVE"
        or not 4 <= int.from_bytes(header[4:8], "little") <= size - 8
    ):
        raise ValueError(f"{path.name} must have a valid RIFF/WAVE header")

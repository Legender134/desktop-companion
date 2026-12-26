"""Bounded, data-only character descriptions shared by packs and user settings."""

from __future__ import annotations

import json
import re
import stat
from collections.abc import Collection, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from types import MappingProxyType
from typing import Literal

from .diagnostic_redaction import redact_sensitive_text


_LIMITS = {"name": 64, "style": 512, "background": 2048, "greeting": 256}
_TAG = re.compile(r"[a-z][a-zA-Z0-9_-]{0,63}")
_ACTION = re.compile(r"[a-z][a-zA-Z0-9-]{0,63}")
_LOCATION = re.compile(
    r"[a-z][a-z0-9+.-]*://|[A-Za-z]:[\\/]|\\\\|(?:^|[\s(:：])(?:~|\.{1,2})?[\\/](?=\S)",
    re.I,
)
_MAX_FILE = 64 * 1024


class PersonaMappingError(ValueError):
    def __init__(self, code: Literal["unavailable_action", "alias_conflict"], message: str) -> None:
        super().__init__(message)
        self.code = code


@dataclass(frozen=True, slots=True, repr=False)
class PetPersonaDefinition:
    name: str
    style: str = ""
    background: str = ""
    greeting: str = ""
    action_hints: Mapping[str, str] = field(default_factory=dict)
    mood_actions: Mapping[str, str] = field(default_factory=dict)

    def __post_init__(self) -> None:
        for key, limit in _LIMITS.items():
            value = getattr(self, key)
            if (not isinstance(value, str) or len(value) > limit
                    or (key == "name" and not value.strip())
                    or any(not (c.isprintable() or c == "\n") for c in value)
                    or _LOCATION.search(value) or redact_sensitive_text(value) != value):
                raise ValueError("Invalid persona text.")
        for key in ("action_hints", "mood_actions"):
            mapping = getattr(self, key)
            if (not isinstance(mapping, Mapping) or len(mapping) > 32
                    or any(not isinstance(k, str) or not _TAG.fullmatch(k)
                           or not isinstance(v, str) or not _ACTION.fullmatch(v)
                           or redact_sensitive_text(k) != k or redact_sensitive_text(v) != v
                           for k, v in mapping.items())):
                raise ValueError("Invalid persona action mapping.")
            object.__setattr__(self, key, MappingProxyType(dict(mapping)))

    def __deepcopy__(self, memo: dict) -> PetPersonaDefinition:
        # Both mapping proxies own private copies containing only strings.
        memo[id(self)] = self
        return self

    def to_dict(self) -> dict:
        return {key: getattr(self, key) for key in _LIMITS} | {
            "actionHints": dict(self.action_hints), "moodActions": dict(self.mood_actions),
        }


def parse_persona(
    raw: object,
    action_ids: Collection[str] | None = None,
    *,
    reserved_action_ids: Collection[str] = (),
) -> PetPersonaDefinition:
    if (not isinstance(raw, dict) or "name" not in raw
            or raw.keys() - (_LIMITS.keys() | {"actionHints", "moodActions", "schemaVersion"})
            or type(raw.get("schemaVersion", 1)) is not int or raw.get("schemaVersion", 1) != 1):
        raise ValueError("Invalid persona fields.")
    persona = PetPersonaDefinition(
        name=raw["name"], style=raw.get("style", ""), background=raw.get("background", ""),
        greeting=raw.get("greeting", ""),
        action_hints=raw.get("actionHints", {}), mood_actions=raw.get("moodActions", {}),
    )
    if action_ids is not None and any(
        action not in action_ids for mapping in (persona.action_hints, persona.mood_actions)
        for action in mapping.values()
    ):
        raise PersonaMappingError("unavailable_action", "Persona mapping references an unknown action.")
    if any(alias in reserved_action_ids and alias != action for alias, action in persona.action_hints.items()):
        raise PersonaMappingError("alias_conflict", "Persona action alias conflicts with an existing action ID.")
    return persona


def load_pack_persona(directory: Path, action_ids: Collection[str]) -> PetPersonaDefinition | None:
    path = directory / "persona.json"
    try:
        info = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(info.st_mode) or not 0 < info.st_size <= _MAX_FILE:
        raise ValueError("Invalid persona.json file.")
    with path.open("rb") as stream:
        data = stream.read(_MAX_FILE + 1)
    if len(data) > _MAX_FILE:
        raise ValueError("Invalid persona.json size.")
    try:
        raw = json.loads(data.decode("utf-8"))
    except (UnicodeError, ValueError, RecursionError):
        raise ValueError("Invalid persona.json encoding or JSON.") from None
    return parse_persona(raw, action_ids)


_BUILTINS = {
    "shiyi": PetPersonaDefinition("十一", "好奇、亲人，用轻快的短句。", "陪在桌边的银黑虎斑猫。",
                                 "喵，你回来啦。", {"wave": "waving"}, {"happy": "waving"}),
    "songyu": PetPersonaDefinition("宋玉", "温和从容，偶尔提起琴曲。", "落云宗白凤峰弟子。", "今日想听曲，还是聊聊？"),
    "ziling": PetPersonaDefinition("紫灵", "机敏坦率，言语亲切。", "修行路上与你作伴的紫灵。", "你来了，近来可好？"),
    "nangongwan3d": PetPersonaDefinition("南宫婉", "沉静体贴，措辞简洁。", "与你相伴修行的南宫婉。", "歇息片刻，说说今日之事吧。"),
    "nangongwan": PetPersonaDefinition("南宫婉", "温婉，偶尔打趣。", "月下屋檐的桌面灵伴。", "今晚月色不错。"),
}


def resolve_persona(pet_id: str, display_name: str, pack: PetPersonaDefinition | None,
                    overrides: Mapping[str, PetPersonaDefinition]) -> PetPersonaDefinition:
    persona = overrides.get(pet_id) or pack or _BUILTINS.get(pet_id)
    if persona is not None:
        return persona
    try:
        return PetPersonaDefinition(display_name[:64], "亲切、自然，简短回应。")
    except ValueError:
        # Legacy display names can contain a path or URL unsuitable for a prompt.
        return PetPersonaDefinition("桌面灵伴")

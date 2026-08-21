from __future__ import annotations

import json
from pathlib import Path
from typing import Any


ROOT = Path(__file__).resolve().parents[1]
CONTRACT_PATH = (
    ROOT
    / "tools"
    / "assets"
    / "liyingning"
    / "rebuild-ep187-v1"
    / "contract.json"
)
EXPECTED_ACTIONS = ["idle", "moveRight", "moveLeft", "salute", "drawSaber"]


def load_contract(path: Path = CONTRACT_PATH) -> dict[str, Any]:
    data = json.loads(path.read_text(encoding="utf-8"))

    source_priority = data.get("sourcePriority")
    if not isinstance(source_priority, list) or not source_priority:
        raise ValueError("source priority must not be empty")
    primary = source_priority[0]
    if primary.get("kind") != "official_episode" or primary.get("episode") != 187:
        raise ValueError("primary source must be official episode 187")

    weapon_states = data.get("weaponStates", {})
    if weapon_states.get("default") != "sheathed_horizontal_rear_right":
        raise ValueError("default weapon state must remain horizontally sheathed")
    if weapon_states.get("salute") != "sheathed_hands_empty":
        raise ValueError("salute weapon state must keep both hands empty")

    if data.get("actions") != EXPECTED_ACTIONS:
        raise ValueError("actions must preserve the approved v3 action contract")

    return data

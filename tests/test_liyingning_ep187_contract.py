from pathlib import Path

import pytest

from tools.liyingning_ep187_contract import load_contract


ROOT = Path(__file__).resolve().parents[1]
CONTRACT = ROOT / "tools/assets/liyingning/rebuild-ep187-v1/contract.json"


def test_ep187_contract_uses_final_episode_states():
    data = load_contract(CONTRACT)

    assert data["sourcePriority"][0]["kind"] == "official_episode"
    assert data["sourcePriority"][0]["episode"] == 187
    assert data["identity"]["expression"] == "cold_composed"
    assert data["weaponStates"]["default"] == "sheathed_horizontal_rear_right"
    assert data["weaponStates"]["salute"] == "sheathed_hands_empty"
    assert data["weaponStates"]["drawSaber"] == (
        "legacy_preview_unsheathed_revalidated"
    )
    assert data["actions"] == [
        "idle",
        "moveRight",
        "moveLeft",
        "salute",
        "drawSaber",
    ]
    assert data["candidateLegacyAssets"] == []
    assert data["selectedLegacyAssets"] == ["liyingning-weapon-reference-v7.png"]


def test_ep187_contract_rejects_unsheathed_default(tmp_path: Path):
    invalid = tmp_path / "contract.json"
    invalid.write_text(
        CONTRACT.read_text(encoding="utf-8").replace(
            '"sheathed_horizontal_rear_right"',
            '"unsheathed_resident"',
        ),
        encoding="utf-8",
    )

    with pytest.raises(ValueError, match="default weapon state"):
        load_contract(invalid)

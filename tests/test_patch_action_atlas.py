"""Unit tests for modular single-action atlas patching (tools/patch_action_atlas.py)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from PIL import Image

from shiyi_desktop_pet.pet_registry import PetRegistry
from tools.patch_action_atlas import patch_single_action


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_shared_strip_pack(root: Path) -> Path:
    pack = root / "modPet"
    pack.mkdir()
    # 2 actions sharing atlas "main": idle (row 0, 2 frames) + wave (row 1, 2 frames)
    # Cell 64x64, cols=2 => strip 128x64
    for r, color in enumerate([(60, 120, 220, 255), (220, 90, 90, 255)]):
        strip = Image.new("RGBA", (128, 64), (0, 0, 0, 0))
        for c in range(2):
            # Draw a 20x24 box in the middle of each 64x64 cell -> lots of transparent border
            for y in range(20, 44):
                for x in range(c * 64 + 22, c * 64 + 42):
                    strip.putpixel((x, y), color)
        strip.save(pack / f"sheet_r0{r}.webp", "WEBP", lossless=True)

    manifest = {
        "spriteVersionNumber": 4,
        "id": "modPet",
        "displayName": "ModPet",
        "description": "Test modular pet",
        "defaultForm": "default",
        "forms": {
            "default": {
                "label": "Default",
                "idleAction": "idle",
                "moveRightAction": "moveRight",
                "moveLeftAction": "moveLeft",
                "representativeAction": "wave",
                "interactionActions": ["wave"],
            }
        },
        "atlases": {
            "main": {
                "path": "sheet_r00.webp",
                "cellWidth": 64,
                "cellHeight": 64,
                "rowStrips": ["sheet_r00.webp", "sheet_r01.webp"],
            }
        },
        "actions": {
            "idle": {
                "label": "Idle",
                "role": "idle",
                "frameCount": 2,
                "frameMs": 100,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 32, "anchorY": 44, "hitTest": True}],
            },
            "moveRight": {
                "label": "MoveRight",
                "role": "move",
                "direction": "right",
                "frameCount": 2,
                "frameMs": 100,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 32, "anchorY": 44, "hitTest": True}],
            },
            "moveLeft": {
                "label": "MoveLeft",
                "role": "move",
                "direction": "left",
                "mirrorOf": "moveRight",
                "frameCount": 2,
                "frameMs": 100,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 32, "anchorY": 44, "hitTest": True}],
            },
            "wave": {
                "label": "Wave",
                "role": "interaction",
                "frameCount": 2,
                "frameMs": 100,
                "loop": False,
                "layers": [{"atlas": "main", "row": 1, "startColumn": 0, "anchorX": 32, "anchorY": 44, "hitTest": True}],
            },
        },
    }
    (pack / "pet.json").write_text(json.dumps(manifest, indent=2), encoding="utf-8")
    return pack


def test_patch_single_action_promotes_shared_action_to_modular_atlas_without_touching_others(tmp_path: Path):
    pack = _make_shared_strip_pack(tmp_path)
    idle_strip_before = _sha256(pack / "sheet_r00.webp")
    wave_strip_before = _sha256(pack / "sheet_r01.webp")

    info = patch_single_action(pack, "wave", crop_tight=True, pad=4, lossless=True, workers=1)

    # Untouched action's strips are byte-for-byte identical!
    assert _sha256(pack / "sheet_r00.webp") == idle_strip_before
    assert _sha256(pack / "sheet_r01.webp") == wave_strip_before

    # Patched action promoted to its own modular atlas with tighter cell & exact anchor shift
    assert info["atlas"] == "actWave"
    assert info["new_cell"][0] < 64 and info["new_cell"][1] < 64
    x0, y0 = info["crop_offset"]
    assert info["anchor"] == (32 - x0, 44 - y0)

    # Resulting pack passes full PetRegistry validation
    defn = PetRegistry._load_definition(pack, is_bundled=False)
    wave_act = next(a for a in defn.actions if a.action_id == "wave")
    idle_act = next(a for a in defn.actions if a.action_id == "idle")
    assert wave_act.layers[0].atlas_id == "actWave"
    assert idle_act.layers[0].atlas_id == "main"

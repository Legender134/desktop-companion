"""Small native manifests shared by registry and rendering tests."""

from functools import lru_cache
import json
from pathlib import Path

from PySide6.QtCore import QBuffer
from PySide6.QtGui import QColor, QImage


def body_layer(row, start_column=0):
    return {"atlas": "character", "row": row, "startColumn": start_column,
            "anchorX": 96, "anchorY": 208, "hitTest": True}


def dynamic_manifest(pet_id="dynamicPet"):
    walk = {"role": "move", "direction": "right", "frameCount": 5,
            "frameDurations": [80, 90, 100, 90, 80], "loop": True,
            "autoplayWeight": 9, "layers": [body_layer(1)]}
    dash = {"role": "burstMove", "direction": "right", "frameCount": 8,
            "frameMs": 90, "travelStartFrame": 3, "travelEndFrame": 6,
            "autoplayWeight": 1, "cooldownMs": 45000, "minDistance": 280,
            "travelDistanceRatio": 0.5, "maxVerticalRatio": 0.1, "layers": [body_layer(3)]}
    return {
        "spriteVersionNumber": 4, "id": pet_id, "displayName": pet_id.title(),
        "description": "Dynamic atlas fixture", "defaultForm": "default",
        "atlases": {"character": {"path": "spritesheet.webp", "cellWidth": 192, "cellHeight": 208}},
        "forms": {"default": {"label": "日常", "idleAction": "rest", "moveRightAction": "walkRight",
                              "moveLeftAction": "walkLeft", "representativeAction": "rest",
                              "interactionActions": ["hello", "manualShowcase"]}},
        "actions": {
            "rest": {"label": "静静陪伴", "role": "idle", "frameCount": 3, "frameMs": 180,
                     "loop": True, "layers": [body_layer(0)]},
            "walkRight": {**walk, "label": "向右轻行"},
            "walkLeft": {**walk, "label": "向左轻行", "direction": "left", "mirrorOf": "walkRight"},
            "hello": {"label": "点头回应", "role": "interaction", "frameCount": 4, "frameMs": 140,
                      "repeatCount": 2, "autoplayWeight": 3, "autoplayGroup": "quiet",
                      "layers": [body_layer(2)]},
            "manualShowcase": {"label": "完整动作展示", "role": "interaction", "frameCount": 2,
                               "frameMs": 140, "includeInShowcase": False,
                               "layers": [body_layer(2, 4)]},
            "dashRight": {**dash, "label": "遁光向右"},
            "dashLeft": {**dash, "label": "遁光向左", "direction": "left", "mirrorOf": "dashRight"},
        },
    }


def write_manifest(root, manifest, *, dirname=None, sprite_bytes=b"fixture"):
    directory = root / (dirname or manifest["id"])
    directory.mkdir(parents=True)
    (directory / "pet.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    for atlas in manifest.get("atlases", {}).values():
        name = atlas["path"]
        if Path(name).name == name:
            (directory / name).write_bytes(sprite_bytes)
    return directory


def dynamic_atlas():
    atlas = QImage(8 * 192, 4 * 208, QImage.Format.Format_RGBA8888)
    atlas.fill(QColor(0, 0, 0, 0))
    for row, used in enumerate((3, 5, 6, 8)):
        for column in range(used):
            atlas.setPixelColor(column * 192 + 5, row * 208 + 5, QColor(255, 255, 255, 255))
    return atlas


@lru_cache(maxsize=16)
def _fixture_webp(width, height, cell_width, cell_height):
    image = QImage(width, height, QImage.Format.Format_RGBA8888)
    image.fill(QColor(0, 0, 0, 0))
    visible = QColor(255, 255, 255, 255)
    for y in range(0, height, cell_height):
        for x in range(0, width, cell_width):
            image.setPixelColor(x, y, visible)
    encoded = QBuffer()
    assert encoded.open(QBuffer.OpenModeFlag.WriteOnly)
    assert image.save(encoded, "WEBP")
    return bytes(encoded.data())


def write_fixture_atlases(directory, manifest):
    """Provide real, inexpensive WebP headers for manifest-only registry tests."""
    for key, atlas in manifest.get("atlases", {}).items():
        if not isinstance(atlas, dict) or set(atlas) != {"path", "cellWidth", "cellHeight"}:
            continue
        path = atlas["path"]
        cell_width, cell_height = atlas["cellWidth"], atlas["cellHeight"]
        if not isinstance(path, str) or Path(path).name != path or not path.endswith(".webp"):
            continue
        if not all(type(size) is int and 0 < size <= 512 for size in (cell_width, cell_height)):
            continue
        columns = 8
        rows = 4
        for action in manifest.get("actions", {}).values():
            if not isinstance(action, dict):
                continue
            for layer in action.get("layers", ()):
                if not isinstance(layer, dict) or layer.get("atlas") != key:
                    continue
                row, column = layer["row"], layer["startColumn"]
                count = action.get("frameCount", 1)
                if all(type(value) is int and 0 <= value <= 512 for value in (row, column, count)):
                    rows = max(rows, row + (column + max(1, count) - 1) // columns + 1)
        if rows * cell_height <= 16_383:
            (directory / path).write_bytes(
                _fixture_webp(columns * cell_width, rows * cell_height, cell_width, cell_height)
            )

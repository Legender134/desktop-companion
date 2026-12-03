from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont


ROOT = Path(__file__).resolve().parents[3]
GATE = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "quality-gate-v3"
FRAME_ROOT = GATE / "runtime-frames"
WHITE_FRAME_ROOT = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "white-state-v3" / "runtime-frames"
LANTERN_FRAME_ROOT = ROOT / "tools" / "assets" / "ziling-redesign-v3" / "lantern-state-v3" / "runtime-frames"
PACK_ROOT = GATE / "candidate-pack"
OUTPUT = PACK_ROOT / "ziling_gate_v3"
REVIEW = GATE / "candidate-review"
CELL = (192, 208)
COLUMNS = 8
MAX_WEBP_BYTES = 32 * 1024 * 1024


ACTION_META: dict[str, dict[str, Any]] = {
    "idle": {
        "label": "静立轻息",
        "role": "idle",
        "loop": True,
        "showInMenu": True,
        "durations": [360, 260, 340, 110, 120, 360, 300, 480],
    },
    "moveRight": {
        "label": "御风轻行向右",
        "role": "move",
        "direction": "right",
        "loop": True,
        "autoplayWeight": 19,
        "showInMenu": True,
        "durations": [100] * 8,
    },
    "moveLeft": {
        "label": "御风轻行向左",
        "role": "move",
        "direction": "left",
        "loop": True,
        "autoplayWeight": 19,
        "showInMenu": True,
        "durations": [100] * 8,
    },
    "gaze": {
        "label": "随眸相望",
        "role": "gaze",
        "showInMenu": False,
        "durations": [100] * 64,
    },
    "burstRight": {
        "label": "紫纱遁光向右",
        "role": "burstMove",
        "direction": "right",
        "repeatCount": 1,
        "travelStartFrame": 3,
        "travelEndFrame": 7,
        "autoplayWeight": 1,
        "cooldownMs": 45000,
        "minDistance": 280,
        "travelDistanceRatio": 0.5,
        "maxVerticalRatio": 0.1,
        "showInMenu": True,
        "durations": [130, 110, 90, 120, 120, 120, 120, 100, 130, 160],
    },
    "burstLeft": {
        "label": "紫纱遁光向左",
        "role": "burstMove",
        "direction": "left",
        "repeatCount": 1,
        "travelStartFrame": 3,
        "travelEndFrame": 7,
        "autoplayWeight": 1,
        "cooldownMs": 45000,
        "minDistance": 280,
        "travelDistanceRatio": 0.5,
        "maxVerticalRatio": 0.1,
        "showInMenu": True,
        "durations": [130, 110, 90, 120, 120, 120, 120, 100, 130, 160],
    },
    "handSalute": {
        "label": "合手见礼",
        "role": "interaction",
        "repeatCount": 1,
        "autoplayWeight": 5,
        "cooldownMs": 18000,
        "showInMenu": True,
        "durations": [220, 130, 170, 340, 260, 150, 130, 220],
    },
    "veilTouch": {
        "label": "轻拢面纱",
        "role": "interaction",
        "repeatCount": 1,
        "autoplayWeight": 4,
        "cooldownMs": 22000,
        "showInMenu": True,
        "durations": [240, 140, 170, 320, 240, 170, 140, 300],
    },
    "quietListen": {
        "label": "静听片刻",
        "role": "interaction",
        "repeatCount": 1,
        "autoplayWeight": 3,
        "cooldownMs": 26000,
        "showInMenu": True,
        "durations": [260, 180, 260, 330, 240, 180, 160, 340],
    },
    "sleeveSettle": {
        "label": "拢袖停稳",
        "role": "interaction",
        "repeatCount": 1,
        "autoplayWeight": 3,
        "cooldownMs": 24000,
        "showInMenu": True,
        "durations": [260, 130, 170, 260, 140, 160, 180, 230, 150, 320],
    },
    "turnBack": {
        "label": "回首相望",
        "role": "interaction",
        "repeatCount": 1,
        "autoplayWeight": 2,
        "cooldownMs": 36000,
        "showInMenu": True,
        "durations": [240, 140, 170, 190, 360, 220, 170, 180, 140, 260],
    },
    "flightDepart": {
        "label": "翩然辞行",
        "role": "interaction",
        "repeatCount": 1,
        "autoplayWeight": 2,
        "cooldownMs": 42000,
        "showInMenu": True,
        "durations": [220, 130, 150, 280, 150, 130, 260, 160, 180, 300],
    },
    "whiteSeatedEnter": {
        "label": "白衣静候",
        "role": "interaction",
        "repeatCount": 1,
        "autoplayWeight": 1,
        "cooldownMs": 180000,
        "showInMenu": True,
        "includeInShowcase": False,
        "durations": [90, 90, 100, 90, 100, 90, 100, 90, 110, 110, 110, 110, 120, 120, 130, 140, 160, 220],
    },
    "whiteSeatedIdle": {
        "label": "白衣端坐",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [420, 320, 420, 110, 120, 420, 320, 540],
    },
    "whiteSeatedVeil": {
        "label": "白衣理纱",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [280, 150, 180, 340, 280, 180, 150, 380],
    },
    "whiteSeatedGlance": {
        "label": "白衣侧眸",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [300, 170, 220, 360, 300, 190, 170, 420],
    },
    "whiteSeatedPendant": {
        "label": "白衣抚坠",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [280, 150, 180, 340, 280, 180, 150, 380],
    },
    "whiteSeatedListen": {
        "label": "白衣静听",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [280, 160, 180, 420, 320, 180, 160, 420],
    },
    "whiteSeatedExit": {
        "label": "白衣起身",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "includeInShowcase": False,
        "durations": [220, 160, 140, 130, 120, 120, 110, 110, 110, 110, 90, 100, 90, 100, 90, 100, 90, 90],
    },
    "lanternFarewellEnter": {
        "label": "灯影辞别",
        "role": "interaction",
        "repeatCount": 1,
        "cooldownMs": 240000,
        "showInMenu": True,
        "includeInShowcase": False,
        "durations": [90, 90, 90, 100, 100, 100, 100, 100, 110, 110, 110, 110, 120, 120, 120, 130, 140, 160, 180, 260],
    },
    "lanternFarewellIdle": {
        "label": "灯影静立",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [360, 260, 300, 240, 110, 150, 320, 520],
    },
    "lanternFarewellSmile": {
        "label": "灯影含笑",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [300, 180, 220, 420, 280, 190, 180, 420],
    },
    "lanternFarewellDowncast": {
        "label": "灯影垂眸",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [300, 180, 220, 280, 420, 320, 260, 220, 180, 440],
    },
    "lanternFarewellTear": {
        "label": "灯影含泪",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [280, 180, 220, 260, 320, 440, 320, 260, 220, 180, 180, 400],
    },
    "lanternFarewellWipe": {
        "label": "灯影拭泪",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [260, 160, 180, 180, 240, 320, 220, 180, 180, 160, 180, 360],
    },
    "lanternFarewellTurn": {
        "label": "灯影回身",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "durations": [260, 160, 180, 210, 380, 280, 210, 180, 160, 360],
    },
    "lanternFarewellExit": {
        "label": "灯影消隐",
        "role": "interaction",
        "repeatCount": 1,
        "showInMenu": False,
        "includeInShowcase": False,
        "durations": [220, 150, 130, 120, 110, 110, 110, 110, 110, 110, 110, 110, 120, 120, 130, 140, 160, 240],
    },
}


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def load_frames(action: str) -> list[Image.Image]:
    if action.startswith("whiteSeated"):
        root = WHITE_FRAME_ROOT
    elif action.startswith("lanternFarewell"):
        root = LANTERN_FRAME_ROOT
    else:
        root = FRAME_ROOT
    paths = sorted((root / action).glob("*.png"))
    expected = len(ACTION_META[action]["durations"])
    if len(paths) != expected:
        raise ValueError(f"{action}: expected {expected} frames, found {len(paths)}")
    frames = [Image.open(path).convert("RGBA") for path in paths]
    for index, frame in enumerate(frames):
        if frame.size != CELL:
            raise ValueError(f"{action}/f{index:02d}: expected {CELL}, got {frame.size}")
        alpha = frame.getchannel("A")
        if any(
            alpha.getpixel(point)
            for point in ((0, 0), (CELL[0] - 1, 0), (0, CELL[1] - 1), (CELL[0] - 1, CELL[1] - 1))
        ):
            raise ValueError(f"{action}/f{index:02d}: a canvas corner is not transparent")
    return frames


def build_manifest(actions: dict[str, list[Image.Image]]) -> tuple[dict[str, Any], list[Image.Image]]:
    cursor = 0
    entries: dict[str, Any] = {}
    all_frames: list[Image.Image] = []
    for action, frames in actions.items():
        meta = ACTION_META[action]
        row, column = divmod(cursor, COLUMNS)
        entry = {
            key: value
            for key, value in meta.items()
            if key != "durations"
        }
        entry["row"] = row
        if column:
            entry["startColumn"] = column
        entry["frameCount"] = len(frames)
        entry["frameDurations"] = list(meta["durations"])
        entries[action] = entry
        all_frames.extend(frames)
        cursor += len(frames)
    manifest = {
        "id": "ziling_gate_v3",
        "displayName": "紫灵 v3 完整候选",
        "description": "用于质量闸门和运行时验证的紫灵 v3 完整候选包，含第79话紫纱常态、第136话白衣静候与第146话灯影辞别状态，不覆盖内置紫灵。",
        "spriteVersionNumber": 3,
        "spritesheetPath": "spritesheet.webp",
        "iconFrame": {"row": 0, "column": 0},
        "gazeAnchorRatio": {"x": 0.5, "y": 0.29},
        "actions": entries,
        "states": {
            "whiteSeated": {
                "label": "白衣静候",
                "enterAction": "whiteSeatedEnter",
                "residentActions": [
                    {"action": "whiteSeatedIdle", "weight": 38},
                    {"action": "whiteSeatedVeil", "weight": 17},
                    {"action": "whiteSeatedGlance", "weight": 17},
                    {"action": "whiteSeatedPendant", "weight": 13},
                    {"action": "whiteSeatedListen", "weight": 15},
                ],
                "exitAction": "whiteSeatedExit",
                "minDurationMs": 20000,
                "rampDurationMs": 15000,
                "maxDurationMs": 55000,
                "exitChanceAfterMin": 10,
                "exitChanceAfterRamp": 28,
            },
            "lanternFarewell": {
                "label": "灯影辞别",
                "enterAction": "lanternFarewellEnter",
                "residentActions": [
                    {"action": "lanternFarewellIdle", "weight": 30},
                    {"action": "lanternFarewellSmile", "weight": 15},
                    {"action": "lanternFarewellDowncast", "weight": 19},
                    {"action": "lanternFarewellTear", "weight": 12},
                    {"action": "lanternFarewellWipe", "weight": 14},
                    {"action": "lanternFarewellTurn", "weight": 10},
                ],
                "exitAction": "lanternFarewellExit",
                "minDurationMs": 35000,
                "rampDurationMs": 20000,
                "maxDurationMs": 75000,
                "exitChanceAfterMin": 5,
                "exitChanceAfterRamp": 18,
            }
        },
    }
    return manifest, all_frames


def build_atlas(frames: list[Image.Image]) -> Image.Image:
    rows = math.ceil(len(frames) / COLUMNS)
    atlas = Image.new("RGBA", (COLUMNS * CELL[0], rows * CELL[1]), (0, 0, 0, 0))
    for index, frame in enumerate(frames):
        row, column = divmod(index, COLUMNS)
        atlas.alpha_composite(frame, (column * CELL[0], row * CELL[1]))
    return atlas


def build_all_frame_board(actions: dict[str, list[Image.Image]]) -> None:
    REVIEW.mkdir(parents=True, exist_ok=True)
    columns = 10
    label_height = 34
    block_heights = {
        action: label_height + math.ceil(len(frames) / columns) * CELL[1]
        for action, frames in actions.items()
    }
    board = Image.new("RGB", (columns * CELL[0], sum(block_heights.values())), (230, 229, 234))
    draw = ImageDraw.Draw(board)
    title_font = font(17)
    small_font = font(12)
    top = 0
    for action, frames in actions.items():
        duration = sum(ACTION_META[action]["durations"])
        draw.rectangle((0, top, board.width, top + label_height - 1), fill=(25, 24, 30))
        draw.text(
            (8, top + 5),
            f"{ACTION_META[action]['label']} / {action} / {len(frames)} frames / {duration / 1000:.2f}s",
            font=title_font,
            fill=(246, 243, 248),
        )
        for index, frame in enumerate(frames):
            x = (index % columns) * CELL[0]
            frame_y = top + label_height + (index // columns) * CELL[1]
            tile = Image.new("RGBA", CELL, (230, 229, 234, 255))
            tile.alpha_composite(frame)
            board.paste(tile.convert("RGB"), (x, frame_y))
            draw.text((x + 5, frame_y + 4), f"f{index:02d}", font=small_font, fill=(35, 31, 42))
        top += block_heights[action]
    board.save(REVIEW / "ziling-candidate-all-frame-light-review-v3.jpg", quality=98, subsampling=0)


def main() -> None:
    actions = {action: load_frames(action) for action in ACTION_META}
    manifest, frames = build_manifest(actions)
    atlas = build_atlas(frames)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    atlas_path = OUTPUT / "spritesheet.webp"
    atlas.save(atlas_path, "WEBP", lossless=True, method=6, exact=True)
    if atlas_path.stat().st_size > MAX_WEBP_BYTES:
        raise ValueError("candidate spritesheet exceeds 32 MiB")
    manifest_path = OUTPUT / "pet.json"
    manifest_path.write_text(json.dumps(manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    build_all_frame_board(actions)
    report = {
        "petId": manifest["id"],
        "actionCount": len(actions),
        "frameCount": len(frames),
        "columns": COLUMNS,
        "rows": atlas.height // CELL[1],
        "atlasSize": list(atlas.size),
        "atlasBytes": atlas_path.stat().st_size,
        "atlasSha256": hashlib.sha256(atlas_path.read_bytes()).hexdigest(),
        "allCornersTransparent": all(
            not any(
                frame.getpixel(point)[3]
                for point in ((0, 0), (CELL[0] - 1, 0), (0, CELL[1] - 1), (CELL[0] - 1, CELL[1] - 1))
            )
            for frame in frames
        ),
        "allLoopsCloseExactly": all(
            action_frames[0].tobytes() == action_frames[-1].tobytes()
            for action, action_frames in actions.items()
            if ACTION_META[action].get("loop")
        ),
        "allOrdinaryRequiredEndpointsCloseExactly": all(
            action_frames[0].tobytes() == action_frames[-1].tobytes()
            for action, action_frames in actions.items()
            if ACTION_META[action].get("role") != "gaze"
            and action not in {
                "whiteSeatedEnter", "whiteSeatedExit",
                "lanternFarewellEnter", "lanternFarewellExit",
            }
        ),
        "stateBoundaryContract": {
            "enterStartsOnPurpleIdle": actions["whiteSeatedEnter"][0].tobytes() == actions["idle"][0].tobytes(),
            "enterEndsOnWhiteBoundary": all(
                actions["whiteSeatedEnter"][-1].tobytes() == actions[action][0].tobytes()
                for action in ("whiteSeatedIdle", "whiteSeatedVeil", "whiteSeatedGlance", "whiteSeatedPendant", "whiteSeatedListen")
            ),
            "allResidentsCloseOnWhiteBoundary": all(
                actions[action][0].tobytes() == actions[action][-1].tobytes() == actions["whiteSeatedEnter"][-1].tobytes()
                for action in ("whiteSeatedIdle", "whiteSeatedVeil", "whiteSeatedGlance", "whiteSeatedPendant", "whiteSeatedListen")
            ),
            "exitStartsOnWhiteBoundary": actions["whiteSeatedExit"][0].tobytes() == actions["whiteSeatedEnter"][-1].tobytes(),
            "exitEndsOnPurpleIdle": actions["whiteSeatedExit"][-1].tobytes() == actions["idle"][0].tobytes(),
            "lanternEnterStartsOnPurpleIdle": actions["lanternFarewellEnter"][0].tobytes() == actions["idle"][0].tobytes(),
            "lanternEnterEndsOnStateBoundary": all(
                actions["lanternFarewellEnter"][-1].tobytes() == actions[action][0].tobytes()
                for action in (
                    "lanternFarewellIdle", "lanternFarewellSmile", "lanternFarewellDowncast",
                    "lanternFarewellTear", "lanternFarewellWipe", "lanternFarewellTurn",
                )
            ),
            "allLanternResidentsCloseOnStateBoundary": all(
                actions[action][0].tobytes()
                == actions[action][-1].tobytes()
                == actions["lanternFarewellEnter"][-1].tobytes()
                for action in (
                    "lanternFarewellIdle", "lanternFarewellSmile", "lanternFarewellDowncast",
                    "lanternFarewellTear", "lanternFarewellWipe", "lanternFarewellTurn",
                )
            ),
            "lanternExitStartsOnStateBoundary": actions["lanternFarewellExit"][0].tobytes() == actions["lanternFarewellEnter"][-1].tobytes(),
            "lanternExitEndsOnPurpleIdle": actions["lanternFarewellExit"][-1].tobytes() == actions["idle"][0].tobytes(),
        },
        "actions": {
            action: {
                "frameCount": len(action_frames),
                "durationMs": sum(ACTION_META[action]["durations"]),
            }
            for action, action_frames in actions.items()
        },
    }
    (REVIEW / "candidate-build-report-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps(report, ensure_ascii=False, indent=2))


if __name__ == "__main__":
    main()

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
GATE = ASSET / "quality-gate-v3"
STATE = ASSET / "lantern-state-v3"
MIST_ROOT = ASSET / "white-state-v3" / "transition-mist"
PURPLE_PATH = GATE / "runtime-frames" / "idle" / "00.png"
LANTERN_PATH = STATE / "state-boundary" / "ziling-lantern-state-boundary-192x208-v3.png"
FRAME_ROOT = STATE / "runtime-frames"
OUTPUT = STATE / "transition-review"
CELL = (192, 208)
ENTER_DURATIONS = [90, 90, 90, 100, 100, 100, 100, 100, 110, 110, 110, 110, 120, 120, 120, 130, 140, 160, 180, 260]
EXIT_DURATIONS = [220, 150, 130, 120, 110, 110, 110, 110, 110, 110, 110, 110, 120, 120, 130, 140, 160, 240]


def font(size: int) -> ImageFont.ImageFont:
    for path in (Path("C:/Windows/Fonts/msyh.ttc"), Path("C:/Windows/Fonts/arial.ttf")):
        if path.exists():
            return ImageFont.truetype(str(path), size)
    return ImageFont.load_default()


def opacity(image: Image.Image, factor: float) -> Image.Image:
    result = image.copy()
    alpha = np.asarray(result.getchannel("A"), dtype=np.float32)
    result.putalpha(Image.fromarray(np.clip(np.rint(alpha * factor), 0, 255).astype(np.uint8), "L"))
    return result


def shifted(image: Image.Image, dx: int = 0, dy: int = 0) -> Image.Image:
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    result.alpha_composite(image, (dx, dy))
    return result


def tinted(image: Image.Image, saturation: float, brightness: float) -> Image.Image:
    alpha = image.getchannel("A")
    rgb = ImageEnhance.Color(image.convert("RGB")).enhance(saturation)
    rgb = ImageEnhance.Brightness(rgb).enhance(brightness)
    result = rgb.convert("RGBA")
    result.putalpha(alpha)
    return result


def overlay(actor: Image.Image, *effects: Image.Image) -> Image.Image:
    result = actor.copy()
    for effect in effects:
        result.alpha_composite(effect)
    return result


def effect_only(*effects: Image.Image) -> Image.Image:
    result = Image.new("RGBA", CELL, (0, 0, 0, 0))
    for effect in effects:
        result.alpha_composite(effect)
    return result


def build_enter(
    purple: Image.Image,
    lantern: Image.Image,
    sparse: Image.Image,
    spiral: Image.Image,
    curtain: Image.Image,
) -> tuple[list[Image.Image], list[str]]:
    # The two actor identities never share a frame. Seven effect-only peak
    # frames completely cover the identity/costume swap.
    frames = [
        purple,
        overlay(purple, opacity(sparse, 0.22)),
        overlay(purple, opacity(sparse, 0.42)),
        overlay(purple, opacity(sparse, 0.66)),
        overlay(purple, opacity(spiral, 0.48)),
        overlay(purple, opacity(spiral, 0.78)),
        effect_only(opacity(spiral, 0.86), opacity(curtain, 0.64)),
        effect_only(opacity(spiral, 0.70), opacity(curtain, 0.84)),
        effect_only(tinted(curtain, 1.02, 1.04)),
        effect_only(tinted(shifted(curtain, 1, 0), 1.06, 1.03)),
        effect_only(tinted(shifted(curtain, -1, 0), 0.98, 1.07)),
        effect_only(opacity(spiral, 0.62), opacity(curtain, 0.92)),
        effect_only(opacity(spiral, 0.82), opacity(curtain, 0.62)),
        overlay(lantern, opacity(spiral, 0.84), opacity(curtain, 0.58)),
        overlay(lantern, opacity(spiral, 0.68)),
        overlay(lantern, opacity(sparse, 0.82)),
        overlay(lantern, opacity(sparse, 0.56)),
        overlay(lantern, opacity(sparse, 0.34)),
        overlay(lantern, opacity(sparse, 0.16)),
        lantern,
    ]
    return frames, ["purple"] * 6 + ["effect-only"] * 7 + ["lantern"] * 7


def build_exit(
    purple: Image.Image,
    lantern: Image.Image,
    sparse: Image.Image,
    spiral: Image.Image,
    curtain: Image.Image,
) -> tuple[list[Image.Image], list[str]]:
    # Exit is deliberately a slightly shorter farewell release, while keeping
    # six fully actor-free frames around the swap.
    frames = [
        lantern,
        overlay(lantern, opacity(sparse, 0.24)),
        overlay(lantern, opacity(sparse, 0.48)),
        overlay(lantern, opacity(spiral, 0.48)),
        overlay(lantern, opacity(spiral, 0.72)),
        overlay(lantern, opacity(spiral, 0.88)),
        effect_only(opacity(spiral, 0.86), opacity(curtain, 0.66)),
        effect_only(opacity(spiral, 0.64), opacity(curtain, 0.90)),
        effect_only(tinted(curtain, 1.02, 1.04)),
        effect_only(tinted(shifted(curtain, -1, 0), 1.06, 1.03)),
        effect_only(tinted(shifted(curtain, 1, 0), 0.98, 1.07)),
        effect_only(opacity(spiral, 0.72), opacity(curtain, 0.78)),
        overlay(purple, opacity(spiral, 0.82), opacity(curtain, 0.58)),
        overlay(purple, opacity(spiral, 0.62)),
        overlay(purple, opacity(sparse, 0.68)),
        overlay(purple, opacity(sparse, 0.42)),
        overlay(purple, opacity(sparse, 0.20)),
        purple,
    ]
    return frames, ["lantern"] * 6 + ["effect-only"] * 6 + ["purple"] * 6


def checker() -> Image.Image:
    result = Image.new("RGBA", CELL, (39, 38, 44, 255))
    draw = ImageDraw.Draw(result)
    for y in range(0, CELL[1], 8):
        for x in range(0, CELL[0], 8):
            if (x // 8 + y // 8) % 2:
                draw.rectangle((x, y, x + 7, y + 7), fill=(81, 79, 87, 255))
    return result


def review(actions: dict[str, list[Image.Image]], dark: bool) -> Image.Image:
    scale = 3
    columns = 5
    label_height = 38
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    rows = sum((len(frames) + columns - 1) // columns for frames in actions.values())
    board = Image.new("RGB", (columns * tile_width, rows * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    row_cursor = 0
    for action, frames in actions.items():
        for index, frame in enumerate(frames):
            left = index % columns * tile_width
            top = (row_cursor + index // columns) * tile_height
            draw.text((left + 7, top + 7), f"{action} f{index:02d}", font=font(17), fill=(245, 243, 248))
            background = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
            background.alpha_composite(frame)
            board.paste(
                background.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST),
                (left, top + label_height),
            )
        row_cursor += (len(frames) + columns - 1) // columns
    return board


def main() -> None:
    purple = Image.open(PURPLE_PATH).convert("RGBA")
    lantern = Image.open(LANTERN_PATH).convert("RGBA")
    sparse = Image.open(MIST_ROOT / "00-sparse.png").convert("RGBA")
    spiral = Image.open(MIST_ROOT / "01-spiral.png").convert("RGBA")
    curtain = Image.open(MIST_ROOT / "02-curtain.png").convert("RGBA")
    enter, enter_layers = build_enter(purple, lantern, sparse, spiral, curtain)
    exit_frames, exit_layers = build_exit(purple, lantern, sparse, spiral, curtain)
    actions = {"lanternFarewellEnter": enter, "lanternFarewellExit": exit_frames}

    if len(enter) != len(ENTER_DURATIONS) or len(exit_frames) != len(EXIT_DURATIONS):
        raise ValueError("lantern transition duration/frame count mismatch")
    if enter[0].tobytes() != purple.tobytes() or enter[-1].tobytes() != lantern.tobytes():
        raise ValueError("lanternFarewellEnter endpoint mismatch")
    if exit_frames[0].tobytes() != lantern.tobytes() or exit_frames[-1].tobytes() != purple.tobytes():
        raise ValueError("lanternFarewellExit endpoint mismatch")
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(frame.getchannel("A").getpixel(point) for frames in actions.values() for frame in frames for point in corners):
        raise ValueError("lantern state transition touches a canvas corner")

    OUTPUT.mkdir(parents=True, exist_ok=True)
    for action, frames in actions.items():
        directory = FRAME_ROOT / action
        directory.mkdir(parents=True, exist_ok=True)
        durations = ENTER_DURATIONS if action == "lanternFarewellEnter" else EXIT_DURATIONS
        for index, frame in enumerate(frames):
            frame.save(directory / f"{index:02d}.png", optimize=True)
        frames[0].save(
            OUTPUT / f"{action}-animation-v3.webp",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=0,
            lossless=True,
            method=6,
        )
    review(actions, False).save(OUTPUT / "ziling-lantern-transitions-light-review-v3.jpg", quality=98, subsampling=0)
    review(actions, True).save(OUTPUT / "ziling-lantern-transitions-edge-review-v3.png", optimize=True)

    records: dict[str, object] = {}
    for action, frames, layers, durations in (
        ("lanternFarewellEnter", enter, enter_layers, ENTER_DURATIONS),
        ("lanternFarewellExit", exit_frames, exit_layers, EXIT_DURATIONS),
    ):
        hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
        records[action] = {
            "frameCount": len(frames),
            "uniquePixelFrames": len(set(hashes)),
            "durationMs": sum(durations),
            "actorLayers": layers,
            "effectOnlyFrames": [index for index, layer in enumerate(layers) if layer == "effect-only"],
            "framesContainingBothPurpleAndLanternActors": [],
            "alphaBoxes": [frame.getchannel("A").getbbox() for frame in frames],
            "hashes": hashes,
        }
    report = {
        "characterCrossfadeUsed": False,
        "characterMorphUsed": False,
        "enterStartsExactPurple": enter[0].tobytes() == purple.tobytes(),
        "enterEndsExactLanternBoundary": enter[-1].tobytes() == lantern.tobytes(),
        "exitStartsExactLanternBoundary": exit_frames[0].tobytes() == lantern.tobytes(),
        "exitEndsExactPurple": exit_frames[-1].tobytes() == purple.tobytes(),
        "actions": records,
    }
    (OUTPUT / "ziling-lantern-transitions-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n",
        encoding="utf-8",
    )
    print(json.dumps({
        "enterFrames": len(enter),
        "exitFrames": len(exit_frames),
        "enterDurationMs": sum(ENTER_DURATIONS),
        "exitDurationMs": sum(EXIT_DURATIONS),
        "enterEffectOnlyFrames": records["lanternFarewellEnter"]["effectOnlyFrames"],  # type: ignore[index]
        "exitEffectOnlyFrames": records["lanternFarewellExit"]["effectOnlyFrames"],  # type: ignore[index]
        "characterCrossfadeUsed": report["characterCrossfadeUsed"],
        "endpointsExact": all(report[key] for key in (
            "enterStartsExactPurple", "enterEndsExactLanternBoundary", "exitStartsExactLanternBoundary", "exitEndsExactPurple"
        )),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()

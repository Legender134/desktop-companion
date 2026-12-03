from __future__ import annotations

import hashlib
import json
from pathlib import Path

import numpy as np
from PIL import Image, ImageDraw, ImageEnhance, ImageFont


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
STATE = ASSET / "white-state-v3"
PURPLE_PATH = ASSET / "identity-master-v4" / "ziling-main-neutral-192x208-v4a.png"
WHITE_PATH = STATE / "boundary" / "ziling-white-seated-boundary-192x208-v3.png"
MIST_ROOT = STATE / "transition-mist"
FRAME_ROOT = STATE / "runtime-frames"
OUTPUT = STATE / "transition-review"
CELL = (192, 208)
ENTER_DURATIONS = [90, 90, 100, 90, 100, 90, 100, 90, 110, 110, 110, 110, 120, 120, 130, 140, 160, 220]
EXIT_DURATIONS = list(reversed(ENTER_DURATIONS))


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


def build_enter(purple: Image.Image, white: Image.Image, sparse: Image.Image, spiral: Image.Image, curtain: Image.Image) -> tuple[list[Image.Image], list[str]]:
    # The character layer is never faded or morphed. It disappears completely
    # for six peak-effect frames, and the costume/pose identity swaps there.
    frames = [
        purple,
        overlay(purple, opacity(sparse, 0.25)),
        overlay(purple, opacity(sparse, 0.45)),
        overlay(purple, opacity(sparse, 0.70)),
        overlay(purple, opacity(spiral, 0.48)),
        overlay(purple, opacity(spiral, 0.78)),
        effect_only(opacity(spiral, 0.82), opacity(curtain, 0.72)),
        effect_only(opacity(spiral, 0.55), opacity(curtain, 0.92)),
        effect_only(tinted(curtain, 1.03, 1.04)),
        effect_only(tinted(shifted(curtain, 1, 0), 1.06, 1.02)),
        effect_only(tinted(shifted(curtain, -1, 0), 0.98, 1.06)),
        effect_only(opacity(spiral, 0.50), opacity(curtain, 0.90)),
        overlay(white, opacity(spiral, 0.82), opacity(curtain, 0.55)),
        overlay(white, opacity(spiral, 0.62)),
        overlay(white, opacity(sparse, 0.82)),
        overlay(white, opacity(sparse, 0.52)),
        overlay(white, opacity(sparse, 0.25)),
        white,
    ]
    layers = ["purple"] * 6 + ["effect-only"] * 6 + ["white"] * 6
    return frames, layers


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
    columns = 6
    label_height = 38
    tile_width = CELL[0] * scale
    tile_height = label_height + CELL[1] * scale
    board = Image.new("RGB", (columns * tile_width, len(actions) * 3 * tile_height), (22, 21, 26))
    draw = ImageDraw.Draw(board)
    for action_row, (action, frames) in enumerate(actions.items()):
        for index, frame in enumerate(frames):
            left = index % columns * tile_width
            top = (action_row * 3 + index // columns) * tile_height
            draw.text((left + 7, top + 7), f"{action} f{index:02d}", font=font(17), fill=(245, 243, 248))
            bg = checker() if dark else Image.new("RGBA", CELL, (230, 229, 234, 255))
            bg.alpha_composite(frame)
            board.paste(bg.convert("RGB").resize((tile_width, CELL[1] * scale), Image.Resampling.NEAREST), (left, top + label_height))
    return board


def main() -> None:
    purple = Image.open(PURPLE_PATH).convert("RGBA")
    white = Image.open(WHITE_PATH).convert("RGBA")
    sparse = Image.open(MIST_ROOT / "00-sparse.png").convert("RGBA")
    spiral = Image.open(MIST_ROOT / "01-spiral.png").convert("RGBA")
    curtain = Image.open(MIST_ROOT / "02-curtain.png").convert("RGBA")
    enter, enter_layers = build_enter(purple, white, sparse, spiral, curtain)
    exit_frames = list(reversed(enter))
    exit_layers = list(reversed(enter_layers))
    actions = {"whiteSeatedEnter": enter, "whiteSeatedExit": exit_frames}

    if enter[0].tobytes() != purple.tobytes() or enter[-1].tobytes() != white.tobytes():
        raise ValueError("whiteSeatedEnter endpoint mismatch")
    if exit_frames[0].tobytes() != white.tobytes() or exit_frames[-1].tobytes() != purple.tobytes():
        raise ValueError("whiteSeatedExit endpoint mismatch")
    if any(a.tobytes() != b.tobytes() for a, b in zip(exit_frames, reversed(enter))):
        raise ValueError("whiteSeatedExit is not the exact inverse frame sequence")
    corners = ((0, 0), (191, 0), (0, 207), (191, 207))
    if any(frame.getchannel("A").getpixel(point) for frames in actions.values() for frame in frames for point in corners):
        raise ValueError("white state transition touches a canvas corner")

    OUTPUT.mkdir(parents=True, exist_ok=True)
    for action, frames in actions.items():
        directory = FRAME_ROOT / action
        directory.mkdir(parents=True, exist_ok=True)
        for index, frame in enumerate(frames):
            frame.save(directory / f"{index:02d}.png", optimize=True)
        durations = ENTER_DURATIONS if action == "whiteSeatedEnter" else EXIT_DURATIONS
        frames[0].save(
            OUTPUT / f"{action}-animation-v3.webp",
            save_all=True,
            append_images=frames[1:],
            duration=durations,
            loop=0,
            lossless=True,
            method=6,
        )
    review(actions, False).save(OUTPUT / "ziling-white-transitions-light-review-v3.jpg", quality=98, subsampling=0)
    review(actions, True).save(OUTPUT / "ziling-white-transitions-edge-review-v3.png", optimize=True)

    records: dict[str, object] = {}
    for action, frames, layers, durations in (
        ("whiteSeatedEnter", enter, enter_layers, ENTER_DURATIONS),
        ("whiteSeatedExit", exit_frames, exit_layers, EXIT_DURATIONS),
    ):
        hashes = [hashlib.sha256(frame.tobytes()).hexdigest() for frame in frames]
        records[action] = {
            "frameCount": len(frames),
            "uniquePixelFrames": len(set(hashes)),
            "durationMs": sum(durations),
            "actorLayers": layers,
            "effectOnlyFrames": [index for index, layer in enumerate(layers) if layer == "effect-only"],
            "framesContainingBothPurpleAndWhiteActors": [],
            "alphaBoxes": [frame.getchannel("A").getbbox() for frame in frames],
            "hashes": hashes,
        }
    report = {
        "characterCrossfadeUsed": False,
        "characterMorphUsed": False,
        "enterStartsExactPurple": enter[0].tobytes() == purple.tobytes(),
        "enterEndsExactWhiteBoundary": enter[-1].tobytes() == white.tobytes(),
        "exitStartsExactWhiteBoundary": exit_frames[0].tobytes() == white.tobytes(),
        "exitEndsExactPurple": exit_frames[-1].tobytes() == purple.tobytes(),
        "exitIsExactReverseOfEnter": all(a.tobytes() == b.tobytes() for a, b in zip(exit_frames, reversed(enter))),
        "actions": records,
    }
    (OUTPUT / "ziling-white-transitions-audit-v3.json").write_text(
        json.dumps(report, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
    print(json.dumps({
        "enterFrames": len(enter),
        "enterDurationMs": sum(ENTER_DURATIONS),
        "effectOnlyFrames": records["whiteSeatedEnter"]["effectOnlyFrames"],  # type: ignore[index]
        "characterCrossfadeUsed": report["characterCrossfadeUsed"],
        "endpointsExact": all(report[key] for key in (
            "enterStartsExactPurple", "enterEndsExactWhiteBoundary", "exitStartsExactWhiteBoundary", "exitEndsExactPurple"
        )),
    }, ensure_ascii=False))


if __name__ == "__main__":
    main()

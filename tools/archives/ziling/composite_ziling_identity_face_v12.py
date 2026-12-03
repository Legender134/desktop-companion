from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
V11 = ASSET / "identity-master-v11"
V12 = ASSET / "identity-master-v12"


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    box = image.getchannel("A").getbbox()
    if box is None:
        raise ValueError("image has no visible pixels")
    return box


def fit_runtime(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = 198 / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, 198), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", (192, 208), (0, 0, 0, 0))
    cell.alpha_composite(subject, ((192 - width) // 2, 4))
    return cell


def face_mask(size: tuple[int, int], variant: str) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    if variant == "focused":
        # The perimeter runs through visually similar dark hair, while the solid
        # center includes the forehead, face outline, eyes, veil, and chin.
        polygon = [
            (515, 214),
            (690, 214),
            (738, 266),
            (755, 342),
            (744, 430),
            (694, 486),
            (660, 503),
            (545, 503),
            (511, 486),
            (461, 430),
            (450, 342),
            (467, 266),
        ]
        feather = 11
    elif variant == "tight":
        polygon = [
            (526, 238),
            (679, 238),
            (718, 278),
            (736, 345),
            (727, 425),
            (681, 478),
            (650, 493),
            (555, 493),
            (524, 478),
            (478, 425),
            (469, 345),
            (487, 278),
        ]
        feather = 9
    else:
        raise ValueError(variant)
    draw.polygon(polygon, fill=255)
    return mask.filter(ImageFilter.GaussianBlur(feather))


def blend(base: Image.Image, donor: Image.Image, mask: Image.Image) -> Image.Image:
    base_array = np.asarray(base.convert("RGBA"), dtype=np.float32)
    donor_array = np.asarray(donor.convert("RGBA"), dtype=np.float32)
    weight = np.asarray(mask, dtype=np.float32)[:, :, None] / 255.0
    result = np.rint(base_array * (1.0 - weight) + donor_array * weight).clip(0, 255).astype(np.uint8)
    return Image.fromarray(result, "RGBA")


def veil_mask(size: tuple[int, int]) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    # Keep the feathered seam inside skin and dark hair. The mask starts below
    # the lower eyelids so candidate 2's approved eyes and brows remain intact.
    polygon = [
        (489, 347),
        (525, 332),
        (680, 332),
        (716, 347),
        (735, 424),
        (685, 477),
        (650, 493),
        (555, 493),
        (520, 477),
        (470, 424),
    ]
    draw.polygon(polygon, fill=255)
    return mask.filter(ImageFilter.GaussianBlur(7))


def green_preview(image: Image.Image) -> Image.Image:
    background = Image.new("RGBA", image.size, (0, 255, 0, 255))
    background.alpha_composite(image)
    return background.convert("RGB")


def diff_stats(base: Image.Image, result: Image.Image) -> dict[str, dict[str, float]]:
    a = np.asarray(base.convert("RGBA"), dtype=np.int16)
    b = np.asarray(result.convert("RGBA"), dtype=np.int16)
    visible = (a[:, :, 3] > 8) | (b[:, :, 3] > 8)
    stats: dict[str, dict[str, float]] = {}
    for name, y0, y1 in (("headFace", 90, 510), ("upperBody", 510, 820), ("lowerBody", 820, 1220)):
        region = visible[y0:y1]
        values = np.abs(a[y0:y1, :, :3] - b[y0:y1, :, :3])[region]
        stats[name] = {
            "meanAbs": round(float(values.mean()), 3),
            "p95": round(float(np.percentile(values, 95)), 3),
            "changedPixelRatio": round(float((np.max(np.abs(a[y0:y1, :, :3] - b[y0:y1, :, :3]), axis=2)[region] > 3).mean()), 5),
        }
    return stats


def make_mask_review(base: Image.Image, donor: Image.Image, outputs: list[tuple[str, Image.Image, Image.Image]]) -> Image.Image:
    crops: list[tuple[str, Image.Image]] = [
        ("v11 base", base.crop((420, 180, 785, 530))),
        ("candidate 2 donor", donor.crop((420, 180, 785, 530))),
    ]
    for name, image, _ in outputs:
        crops.append((name, image.crop((420, 180, 785, 530))))
    tile = (730, 700)
    board = Image.new("RGB", (tile[0] * len(crops), tile[1]), (235, 235, 238))
    draw = ImageDraw.Draw(board)
    for index, (label, crop) in enumerate(crops):
        view = Image.new("RGBA", crop.size, (246, 246, 248, 255))
        view.alpha_composite(crop)
        view = view.convert("RGB").resize((700, 671), Image.Resampling.LANCZOS)
        board.paste(view, (index * tile[0] + 15, 29))
        draw.text((index * tile[0] + 20, 7), label, fill=(20, 20, 25))
    return board


def main() -> None:
    base = Image.open(V11 / "ziling-main-neutral-alpha-v11.png").convert("RGBA")
    donor = Image.open(V12 / "ziling-main-neutral-alpha-v12-candidate2.png").convert("RGBA")
    veil_donor = Image.open(V12 / "ziling-main-neutral-alpha-v12-candidate3-plain-veil.png").convert("RGBA").crop((0, 0, *base.size))
    clean_face = blend(donor, veil_donor, veil_mask(base.size))
    clean_face.save(V12 / "ziling-main-neutral-alpha-v12-clean-face-donor.png")
    outputs: list[tuple[str, Image.Image, Image.Image]] = []
    for variant in ("focused", "tight"):
        mask = face_mask(base.size, variant)
        result = blend(base, donor, mask)
        outputs.append((variant, result, mask))
        result.save(V12 / f"ziling-main-neutral-alpha-v12-composite-{variant}.png")
        green_preview(result).save(V12 / f"ziling-main-neutral-green-v12-composite-{variant}.png")
        fit_runtime(result).save(V12 / f"ziling-main-neutral-192x208-v12-composite-{variant}.png")
        mask.save(V12 / f"ziling-v12-face-mask-{variant}.png")
        print(variant, diff_stats(base, result))

    make_mask_review(base, donor, outputs).save(V12 / "ziling-v12-composite-face-review.png")

    final_mask = face_mask(base.size, "tight")
    final = blend(base, clean_face, final_mask)
    final.save(V12 / "ziling-main-neutral-alpha-v12.png")
    green_preview(final).save(V12 / "ziling-main-neutral-green-v12.png")
    fit_runtime(final).save(V12 / "ziling-main-neutral-192x208-v12.png")
    print("final", diff_stats(base, final))


if __name__ == "__main__":
    main()

from __future__ import annotations

from pathlib import Path

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFilter


ROOT = Path(__file__).resolve().parents[3]
ASSET = ROOT / "tools" / "assets" / "ziling-redesign-v3"
V11 = ASSET / "identity-master-v11"
V13 = ASSET / "identity-master-v13"


def alpha_bbox(image: Image.Image) -> tuple[int, int, int, int]:
    box = image.getchannel("A").getbbox()
    if box is None:
        raise ValueError("empty image")
    return box


def fit_runtime(image: Image.Image) -> Image.Image:
    subject = image.crop(alpha_bbox(image))
    scale = 198 / subject.height
    width = round(subject.width * scale)
    subject = subject.resize((width, 198), Image.Resampling.LANCZOS)
    cell = Image.new("RGBA", (192, 208), (0, 0, 0, 0))
    cell.alpha_composite(subject, ((192 - width) // 2, 4))
    return cell


def blend(base: Image.Image, donor: Image.Image, mask: Image.Image) -> Image.Image:
    a = np.asarray(base.convert("RGBA"), dtype=np.float32)
    b = np.asarray(donor.convert("RGBA"), dtype=np.float32)
    weight = np.asarray(mask, dtype=np.float32)[:, :, None] / 255.0
    result = np.rint(a * (1.0 - weight) + b * weight).clip(0, 255).astype(np.uint8)
    return Image.fromarray(result, "RGBA")


def lower_face_mask(size: tuple[int, int]) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    # Starts below the pupils: v11's eyes, brows, forehead and head size remain.
    polygon = [
        (505, 378), (540, 373), (600, 372), (665, 373), (700, 378),
        (722, 414), (716, 461), (692, 493), (650, 516),
        (550, 516), (510, 493), (486, 461), (480, 414),
    ]
    draw.polygon(polygon, fill=255)
    return mask.filter(ImageFilter.GaussianBlur(9))


def pattern_cleanup_mask(size: tuple[int, int]) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    # Remove the rigid gold/purple lattice while leaving nose and lips readable.
    draw.polygon([(500, 397), (558, 396), (575, 443), (560, 480), (510, 486), (493, 446)], fill=235)
    draw.polygon([(647, 396), (705, 397), (712, 446), (695, 486), (645, 480), (630, 443)], fill=235)
    draw.ellipse((585, 385, 618, 416), fill=205)
    draw.polygon([(554, 452), (650, 452), (672, 510), (532, 510)], fill=185)
    return mask.filter(ImageFilter.GaussianBlur(7))


def final_face_mask(size: tuple[int, int]) -> Image.Image:
    mask = Image.new("L", size, 0)
    draw = ImageDraw.Draw(mask)
    # Retain v11 eyebrows/forehead. Include face and only the short veil section;
    # fade out before the donor's overlong neck drape.
    polygon = [
        (505, 367), (545, 350), (600, 347), (660, 350), (700, 367),
        (718, 418), (710, 471), (682, 502), (645, 512),
        (558, 512), (520, 502), (492, 471), (484, 418),
    ]
    draw.polygon(polygon, fill=255)
    return mask.filter(ImageFilter.GaussianBlur(8))


def soften_old_veil(image: Image.Image) -> Image.Image:
    rgba = np.asarray(image.convert("RGBA"), dtype=np.float32)
    rgb = rgba[:, :, :3].astype(np.uint8)
    smooth = cv2.GaussianBlur(rgb, (31, 31), 0).astype(np.float32)
    weight = np.asarray(pattern_cleanup_mask(image.size), dtype=np.float32)[:, :, None] / 255.0
    rgba[:, :, :3] = rgba[:, :, :3] * (1.0 - weight) + smooth * weight
    return Image.fromarray(np.rint(rgba).clip(0, 255).astype(np.uint8), "RGBA")


def add_plain_veil(image: Image.Image) -> Image.Image:
    width, height = image.size
    mask = Image.new("L", (width, height), 0)
    draw = ImageDraw.Draw(mask)
    # Broad hanging trapezoid: sides and hem do not trace or point at the chin.
    polygon = [
        (516, 390), (555, 387), (600, 384), (650, 387), (687, 390),
        (700, 456), (687, 506), (642, 515), (600, 518),
        (558, 515), (513, 506), (500, 456),
    ]
    draw.polygon(polygon, fill=255)
    mask = mask.filter(ImageFilter.GaussianBlur(2.2))

    rgba = np.asarray(image.convert("RGBA"), dtype=np.float32)
    yy, xx = np.mgrid[0:height, 0:width]
    # Slightly lighter over the center so nose, lips and the rounded chin survive.
    center_clear = np.exp(-(((xx - 601.0) / 80.0) ** 2 + ((yy - 440.0) / 85.0) ** 2))
    opacity = (0.255 - 0.075 * center_clear) * (np.asarray(mask, dtype=np.float32) / 255.0)
    veil_rgb = np.zeros_like(rgba[:, :, :3])
    veil_rgb[:, :, 0] = 151
    veil_rgb[:, :, 1] = 103
    veil_rgb[:, :, 2] = 193
    rgba[:, :, :3] = rgba[:, :, :3] * (1.0 - opacity[:, :, None]) + veil_rgb * opacity[:, :, None]
    result = Image.fromarray(np.rint(rgba).clip(0, 255).astype(np.uint8), "RGBA")

    # Fine nearly horizontal binding and a very quiet self-color hem.
    overlay = Image.new("RGBA", result.size, (0, 0, 0, 0))
    line = ImageDraw.Draw(overlay)
    line.line([(516, 390), (555, 387), (600, 384), (650, 387), (687, 390)], fill=(117, 73, 163, 120), width=2)
    line.line([(513, 506), (558, 515), (600, 518), (642, 515), (687, 506)], fill=(135, 88, 178, 35), width=1)
    result.alpha_composite(overlay)
    return result


def green_preview(image: Image.Image) -> Image.Image:
    background = Image.new("RGBA", image.size, (0, 255, 0, 255))
    background.alpha_composite(image)
    return background.convert("RGB")


def main() -> None:
    base = Image.open(V11 / "ziling-main-neutral-alpha-v11.png").convert("RGBA")
    donor = Image.open(V13 / "ziling-main-neutral-alpha-v13-candidate1.png").convert("RGBA").crop((0, 0, *base.size))
    corrected_face = blend(base, donor, lower_face_mask(base.size))
    corrected_face = soften_old_veil(corrected_face)
    diagnostic_local_veil = add_plain_veil(corrected_face)

    veil_donor = Image.open(V13 / "ziling-main-neutral-alpha-v13-plain-veil-donor.png").convert("RGBA").crop((0, 0, *base.size))
    final = blend(base, veil_donor, final_face_mask(base.size))

    corrected_face.save(V13 / "ziling-main-neutral-alpha-v13-round-face-before-plain-veil.png")
    diagnostic_local_veil.save(V13 / "ziling-main-neutral-alpha-v13-rejected-local-veil.png")
    final.save(V13 / "ziling-main-neutral-alpha-v13.png")
    green_preview(final).save(V13 / "ziling-main-neutral-green-v13.png")
    fit_runtime(final).save(V13 / "ziling-main-neutral-192x208-v13.png")


if __name__ == "__main__":
    main()

from PIL import Image, ImageDraw
import numpy as np
import pytest

from tools.pet_pipeline import matting
from tools.pet_pipeline.spec import MattingConfig


def _over(pixel, background):
    foreground = Image.new("RGBA", (1, 1), pixel)
    return Image.alpha_composite(Image.new("RGBA", (1, 1), background), foreground).getpixel((0, 0))[:3]


@pytest.mark.parametrize("height", [1440, 3840])
@pytest.mark.parametrize("background", [(109, 112, 118), (138, 138, 138)])
def test_optical_rescue_preserves_neural_body_and_reconstructs_light(height, background):
    size = (height * 9 // 16, height)
    plate = Image.new("RGB", size, background)
    neural = Image.new("RGBA", size)

    def sample(box, color, neural_pixel=(0, 0, 0, 0)):
        left, top, right, bottom = (round(value * height / 1440) for value in box)
        plate.paste(color, (left, top, right, bottom))
        neural.paste(neural_pixel, (left, top, right, bottom))
        return (left + right) // 2, (top + bottom) // 2

    body = sample((265, 430, 520, 930), (214, 181, 166), (214, 181, 166, 255))
    neutral_body = sample((310, 630, 360, 690), background, (*background, 255))
    sleeve = sample((505, 580, 565, 740), (247, 248, 252), (247, 248, 252, 255))
    hair = sample((286, 395, 487, 455), (32, 28, 41), (32, 28, 41, 240))
    fringe_plate = tuple(channel - 4 for channel in background)
    hair_edge = sample((286, 394, 487, 395), fringe_plate, (37, 31, 44, 96))
    prop_color = (124, 79, 35)
    prop = sample((120, 418, 152, 450), prop_color)
    shadow = tuple(channel - offset for channel, offset in zip(background, (26, 20, 16), strict=True))
    sample((580, 390, 750, 540), shadow, (*shadow, 210))
    white_light = (255, 255, 255, 74)
    light_center = sample((611, 420, 719, 510), _over(white_light, background), (*background, 135))
    faint_light = sample((582, 550, 742, 554), _over((255, 255, 255, 32), background))
    tinted_light = (255, 205, 235, 96)
    tinted = sample((170, 320, 230, 335), _over(tinted_light, background))
    sparkle_color = _over((255, 255, 255, 160), background)
    sparkle = sample((160, 362, 163, 363), sparkle_color)
    sample((161, 361, 162, 364), sparkle_color)
    weak_speck = sample((176, 375, 179, 377), tuple(channel + 12 for channel in background))
    plate.putpixel((80, 80), (255, 255, 255))

    width = size[0]
    corners = [(0, 0, 4, 4), (width - 4, 0, width, 4),
               (0, height - 4, 4, height), (width - 4, height - 4, width, height)]
    for corner in corners:
        neural.paste((255, 0, 255, 255), corner)

    result = matting.apply_optical_fx_rescue(plate, neural)

    for position in (body, neutral_body, sleeve, hair, hair_edge):
        assert result.getpixel(position) == neural.getpixel(position)
    assert result.getpixel(prop) == (*prop_color, 255)
    assert result.getpixel((round(590 * height / 1440), round(400 * height / 1440))) == (0, 0, 0, 0)
    assert result.getpixel(sparkle) == pytest.approx((255, 255, 255, 160), abs=3)
    assert result.getpixel(weak_speck) == (0, 0, 0, 0)
    assert result.getpixel((80, 80)) == (0, 0, 0, 0)
    for corner in corners:
        assert result.crop(corner).getextrema() == ((0, 0),) * 4
    faint = result.getpixel(faint_light)
    assert _over(faint, (255, 255, 255)) == pytest.approx((255, 255, 255), abs=1)
    assert min(_over(faint, (20, 20, 20))) >= 35

    for position, foreground in ((light_center, white_light), (tinted, tinted_light)):
        recovered = result.getpixel(position)
        assert recovered == pytest.approx(foreground, abs=3)
        # The recorded studio plate has already rounded each channel to a byte.
        for desktop in ((255, 255, 255), (20, 20, 20), background):
            assert _over(recovered, desktop) == pytest.approx(_over(foreground, desktop), abs=2)


def test_optical_rescue_and_luminous_cleanup_keep_fringes_and_replace_opaque_glow():
    background = (128, 128, 128)
    plate = Image.new("RGB", (256, 256), background)
    neural = Image.new("RGBA", plate.size)
    plate.paste((253, 252, 250), (85, 40, 151, 209))
    neural.paste((253, 252, 250, 255), (85, 40, 151, 209))
    plate.paste((134, 134, 134), (84, 40, 85, 209))
    neural.paste((219, 215, 204, 42), (84, 40, 85, 209))

    # Model a translucent source that the neural matte interpreted as opaque.
    foreground = (255, 158, 146, 44)
    recorded = _over(foreground, background)
    plate.paste(recorded, (191, 95, 222, 158))
    neural.paste((*recorded, 255), (191, 95, 222, 158))
    # An opaque artifact near the backdrop has no material or light to recover.
    neural.paste((*background, 255), (196, 170, 222, 194))

    result = matting.apply_optical_fx_rescue(
        plate, neural, luminous_glow_clean=True,
        opaque_glow_regions=((0.7, 0.25, 0.95, 0.8),),
    )

    assert result.getpixel((100, 110)) == neural.getpixel((100, 110))
    assert result.getpixel((84, 110)) == neural.getpixel((84, 110))
    for pos in ((200, 127), (200, 128)):
        assert result.getpixel(pos) == pytest.approx(foreground, abs=3)
    assert result.getpixel((200, 177)) == (0, 0, 0, 0)


@pytest.mark.parametrize("background", [(109, 112, 118), (138, 138, 138)])
def test_optical_rescue_reconstructs_an_annulus_misclassified_as_body(background):
    plate = Image.new("RGB", (420, 340), background)
    neural = Image.new("RGBA", plate.size)
    recorded_glow = _over((255, 255, 255, 72), background)
    halo = tuple(channel - 14 for channel in background)
    for image, rim_fill, inner_fill in (
        (plate, recorded_glow, halo),
        (neural, (*recorded_glow, 215), (*halo, 92)),
    ):
        draw = ImageDraw.Draw(image)
        draw.ellipse((245, 75, 389, 219), fill=rim_fill)
        draw.ellipse((258, 88, 376, 206), fill=inner_fill)

    plate.paste((33, 28, 41), (80, 60, 150, 250))
    neural.paste((33, 28, 41, 255), (80, 60, 150, 250))
    plate.paste((246, 248, 253), (138, 105, 181, 189))
    neural.paste((246, 248, 253, 212), (138, 105, 181, 189))
    plate.paste(background, (100, 150, 127, 195))
    neural.paste((*background, 87), (100, 150, 127, 195))

    result = matting.apply_optical_fx_rescue(plate, neural)

    assert result.getpixel((165, 145)) == neural.getpixel((165, 145))
    assert result.getpixel((110, 170)) == (0, 0, 0, 0)
    rim = result.getpixel((316, 80))
    center = result.getpixel((316, 145))
    for desktop in ((255, 255, 255), (20, 20, 20)):
        assert _over(center, desktop) == desktop
        assert _over(rim, desktop) == pytest.approx(_over((255, 255, 255, 72), desktop), abs=2)


@pytest.mark.parametrize("ring_alpha", [217, 255])
def test_touching_luminous_ring_does_not_anchor_its_backdrop(ring_alpha):
    background = (109, 111, 123)
    plate = Image.new("RGB", (320, 260), background)
    neural = Image.new("RGBA", plate.size)
    rim = (235, 255, 253, 76)
    recorded = _over(rim, background)
    faint = _over((208, 255, 250, 24), background)
    for image, edge, inside, wash in (
        (plate, recorded, background, faint),
        (neural, (*recorded, ring_alpha), (*background, 255), (*faint, 236)),
    ):
        draw = ImageDraw.Draw(image)
        draw.ellipse((112, 40, 280, 208), fill=inside, outline=edge, width=9)
        draw.rectangle((160, 135, 231, 158), fill=wash)
    for image, alpha_suffix in ((plate, ()), (neural, (255,))):
        image.paste((57, 48, 72) + alpha_suffix, (44, 68, 99, 202))
        image.paste((218, 215, 224) + alpha_suffix, (85, 100, 118, 152))

    result = matting.apply_optical_fx_rescue(plate, neural)

    assert result.getpixel((114, 125)) == (218, 215, 224, 255)
    assert result.getpixel((62, 90)) == (57, 48, 72, 255)
    assert result.crop((145, 85, 239, 128)).getbbox() is None
    for point in ((196, 44), (276, 124), (196, 204)):
        for desktop in ((255, 255, 255), (20, 24, 32), background):
            assert _over(result.getpixel(point), desktop) == pytest.approx(_over(rim, desktop), abs=2)
    assert 0 < result.getpixel((180, 144))[3] <= 26


def test_small_touching_ring_stays_translucent_in_a_wide_shot():
    background = (109, 111, 123)
    rim = (235, 255, 253, 76)
    plate = Image.new("RGB", (320, 260), background)
    neural = Image.new("RGBA", plate.size)
    for image, suffix in ((plate, ()), (neural, (255,))):
        draw = ImageDraw.Draw(image)
        draw.ellipse(
            (93, 100, 117, 124), fill=background + suffix,
            outline=_over(rim, background) + suffix, width=4,
        )
        draw.rectangle((53, 76, 94, 146), fill=(57, 48, 72) + suffix)

    result = matting.apply_optical_fx_rescue(plate, neural)

    assert result.crop((101, 108, 110, 117)).getbbox() is None
    assert result.getpixel((90, 112)) == (57, 48, 72, 255)
    dark = (20, 24, 32)
    assert _over(result.getpixel((116, 112)), dark) == pytest.approx(_over(rim, dark), abs=2)


def test_cool_white_cloth_supports_its_own_shaded_fold():
    background = (138, 138, 138)
    plate = Image.new("RGB", (320, 260), background)
    neural = Image.new("RGBA", plate.size)
    garment = (77, 44, 211, 214)
    for image, suffix in ((plate, ()), (neural, (255,))):
        image.paste((205, 208, 211) + suffix, garment)
        image.paste((150, 151, 153) + suffix, (112, 82, 175, 153))

    result = matting.apply_optical_fx_rescue(plate, neural)

    np.testing.assert_array_equal(np.asarray(result.crop(garment)), np.asarray(neural.crop(garment)))


def test_optical_rescue_repairs_a_pigmented_panel_under_sparkles():
    background = (109, 111, 123)
    plate = Image.new("RGB", (240, 260), background)
    neural = Image.new("RGBA", plate.size)
    teal = (91, 111, 117)
    panel = (80, 70, 145, 219)
    plate.paste(teal, panel)
    neural.paste((*teal, 254), panel)
    plate.paste((44, 74, 81), (72, 55, 92, 219))
    neural.paste((44, 74, 81, 254), (72, 55, 92, 219))
    for y, alpha in ((95, 0), (118, 60), (141, 150), (164, 203)):
        neural.paste((*teal, alpha), (88, y, 139, y + 14))
        plate.paste((167, 224, 226), (111, y + 5, 115, y + 9))
    # The lining lightens toward its hem between two pigmented folds.
    plate.paste((97, 115, 120), (100, 187, 117, 219))
    plate.paste((105, 123, 128), (117, 187, 133, 219))
    neural.paste((0, 0, 0, 0), (100, 187, 133, 219))
    # Equally dark cast shadows can touch the fabric or lie elsewhere on the set.
    shadow = tuple(value - 21 for value in background)
    for box in ((145, 98, 178, 182), (26, 110, 54, 170)):
        plate.paste(shadow, box)
        neural.paste((*shadow, 192), box)
    # A thin translucent purple hem also touches the opaque teal panel.
    purple_hem = _over((57, 36, 149, 60), background)
    plate.paste(purple_hem, (145, 186, 172, 217))
    neural.paste((*purple_hem, 25), (145, 186, 172, 217))

    result = np.asarray(matting.apply_optical_fx_rescue(plate, neural))

    for y in (95, 118, 141, 164):
        repaired = result[y:y + 14, 94:137]
        assert np.all(repaired[:, :, 3] == 255)
        np.testing.assert_array_equal(repaired[:, :, :3], np.asarray(plate)[y:y + 14, 94:137])
    assert np.all(result[187:219, 100:133, 3] == 255)
    assert not result[220:229, 100:133].any()
    assert not result[102:178, 148:175].any()
    assert not result[112:168, 28:52].any()
    assert np.all(result[189:214, 148:169, 3] < 204)


def test_optical_matte_cache_uses_each_plate_and_tracks_each_frame(tmp_path, monkeypatch):
    plates = [Image.new("RGB", (64, 64), (shade,) * 3) for shade in (120, 141, 145, 153)]
    conf = MattingConfig()
    sampled_backgrounds = []

    def fake_neural_matte(frame, config, *, bg_rgb):
        assert config is conf
        sampled_backgrounds.append(tuple(bg_rgb))
        return Image.new("RGBA", frame.size)

    monkeypatch.setattr(matting, "matte_frame", fake_neural_matte)

    def build():
        return matting.matte_frame_paths_cached(plates, conf, tmp_path, "optical", rescue_optical_fx=True)

    first = build()
    assert sampled_backgrounds == [(shade,) * 3 for shade in (120, 141, 145, 153)]
    for path in first:
        with Image.open(path) as frame:
            assert frame.getbbox() is None
    assert build() == first
    assert len(sampled_backgrounds) == 4

    # The previous thumbnail signature sampled only frames 0, 2, and 3.
    plates[1].paste((255, 242, 221), (25, 25, 35, 35))
    second = build()
    assert second != first
    with Image.open(second[1]) as frame:
        assert frame.getpixel((30, 30)) == (255, 242, 221, 255)

from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
ASSETS = ROOT / "tools/assets/liyingning/rebuild-ep187-v1/transparent"
WEAPON = ASSETS / "liyingning-weapon-reference-v7.png"


def test_core_keyposes_are_transparent_full_body_images():
    expected = {
        "liyingning-ep187-idle-open-v1.png",
        "liyingning-ep187-idle-blink-v1.png",
        *{
            f"liyingning-ep187-move-{direction}-{phase}-v1.png"
            for direction in ("right", "left")
            for phase in ("contact", "pass", "high", "push")
        },
        *{
            f"liyingning-ep187-salute-{phase}-v1.png"
            for phase in ("ready", "join", "bow", "hold", "recover")
        },
        *{
            f"liyingning-ep187-draw-saber-{phase}-v1.png"
            for phase in ("ready", "grip", "draw", "clear", "display", "return")
        },
    }

    for name in expected:
        with Image.open(ASSETS / name) as source:
            image = source.convert("RGBA")
        assert image.width >= 1024 and image.height >= 1024
        alpha = image.getchannel("A")
        assert alpha.getextrema()[0] == 0
        assert alpha.getbbox() is not None
        for corner in (
            (0, 0),
            (image.width - 1, 0),
            (0, image.height - 1),
            (image.width - 1, image.height - 1),
        ):
            assert alpha.getpixel(corner) == 0

        visible_alpha = [
            value for value in alpha.get_flattened_data() if value >= 32
        ]
        assert visible_alpha
        opaque_ratio = sum(value >= 250 for value in visible_alpha) / len(
            visible_alpha
        )
        assert opaque_ratio >= 0.94

        magenta_pixels = sum(
            1
            for red, green, blue, pixel_alpha in image.get_flattened_data()
            if pixel_alpha >= 32 and red >= 180 and blue >= 150 and green <= 70
        )
        assert magenta_pixels <= 12


def test_selected_saber_template_has_full_handle_and_blade_profile():
    with Image.open(WEAPON) as source:
        weapon = source.convert("RGBA")
    alpha = weapon.getchannel("A")
    bbox = alpha.getbbox()
    assert bbox is not None
    profile = weapon.crop(bbox)
    profile_alpha = profile.getchannel("A")
    assert profile.height >= profile.width * 6
    assert profile_alpha.crop(
        (0, 0, profile.width, profile.height // 3)
    ).getbbox() is not None
    assert profile_alpha.crop(
        (0, profile.height * 2 // 3, profile.width, profile.height)
    ).getbbox() is not None

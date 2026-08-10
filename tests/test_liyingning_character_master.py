from pathlib import Path

from PIL import Image


ROOT = Path(__file__).resolve().parents[1]
CHROMA = ROOT / "tools/assets/liyingning/chroma/liyingning-character-master-v2.png"
MASTER = ROOT / "tools/assets/liyingning/transparent/liyingning-character-master-v2.png"


def test_liyingning_character_master_sources_exist():
    assert CHROMA.is_file()
    assert MASTER.is_file()


def test_liyingning_character_master_has_clean_transparency_and_padding():
    assert MASTER.is_file()
    with Image.open(MASTER) as source:
        image = source.convert("RGBA")
    assert image.width >= 768
    assert image.height >= 768
    alpha = image.getchannel("A")
    bbox = alpha.point(lambda value: 255 if value >= 32 else 0).getbbox()
    assert bbox is not None
    assert bbox[0] >= 8 and bbox[1] >= 8
    assert bbox[2] <= image.width - 8 and bbox[3] <= image.height - 8
    for corner in (
        (0, 0),
        (image.width - 1, 0),
        (0, image.height - 1),
        (image.width - 1, image.height - 1),
    ):
        assert alpha.getpixel(corner) == 0
    visible = sum(1 for value in alpha.get_flattened_data() if value >= 32)
    coverage = visible / (image.width * image.height)
    assert 0.08 <= coverage <= 0.72


def test_liyingning_character_master_has_no_visible_magenta_spill():
    assert MASTER.is_file()
    with Image.open(MASTER) as source:
        image = source.convert("RGBA")
    magenta_pixels = sum(
        1
        for red, green, blue, alpha in image.get_flattened_data()
        if alpha >= 32 and red >= 180 and blue >= 150 and green <= 70
    )
    assert magenta_pixels <= 12

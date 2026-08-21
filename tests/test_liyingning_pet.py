import json
from hashlib import sha256

from PIL import Image

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.resource_locator import resource_root
from tools import build_liyingning_pet as builder


PET_ROOT = resource_root() / "pets" / "liyingning"
ACTION_ORDER = ("idle", "moveRight", "moveLeft", "salute", "drawSaber")
FRAME_COUNTS = (8, 8, 8, 10, 12)


def _cell(atlas: Image.Image, row: int, column: int) -> Image.Image:
    return atlas.crop(
        (
            column * builder.CELL_WIDTH,
            row * builder.CELL_HEIGHT,
            (column + 1) * builder.CELL_WIDTH,
            (row + 1) * builder.CELL_HEIGHT,
        )
    )


def _alpha_bbox(cell: Image.Image) -> tuple[int, int, int, int]:
    bbox = cell.getchannel("A").point(lambda alpha: 255 if alpha >= 32 else 0).getbbox()
    assert bbox is not None
    return bbox


def _visible_hash(cell: Image.Image) -> str:
    rgba = cell.convert("RGBA")
    visible = Image.new("RGBA", rgba.size, (0, 0, 0, 0))
    visible.paste(rgba, mask=rgba.getchannel("A"))
    return sha256(visible.tobytes()).hexdigest()


def test_liyingning_episode187_pack_loads_with_five_actions():
    catalog = AnimationCatalog.load_pet("liyingning")

    assert catalog.display_name == "李缨宁"
    assert catalog.atlas_size == (2304, 1040)
    assert tuple(catalog.action_ids) == ACTION_ORDER
    assert tuple(len(catalog.frames(action)) for action in ACTION_ORDER) == FRAME_COUNTS
    assert dict(catalog.action_menu_items()) == {
        "静候前辈": "idle",
        "轻步向右": "moveRight",
        "轻步向左": "moveLeft",
        "抱拳拜见": "salute",
        "化刀出鞘": "drawSaber",
    }
    assert catalog.showcase_actions() == ("salute", "drawSaber")


def test_liyingning_manifest_encodes_episode187_weapon_contract():
    assert {path.name for path in PET_ROOT.iterdir()} == {"pet.json", "spritesheet.webp"}
    manifest = json.loads((PET_ROOT / "pet.json").read_text(encoding="utf-8"))

    assert manifest["id"] == "liyingning"
    assert manifest["spriteVersionNumber"] == 3
    assert manifest["spritesheetPath"] == "spritesheet.webp"
    assert "第187话" in manifest["description"]
    assert "右后腰" in manifest["description"]
    assert "空手" in manifest["description"]
    assert "独立出鞘" in manifest["description"]
    assert tuple(manifest["actions"]) == ACTION_ORDER

    idle, right, left, salute, draw = (
        manifest["actions"][action] for action in ACTION_ORDER
    )
    assert idle["role"] == "idle" and idle["loop"] is True
    assert right["role"] == "move" and right["direction"] == "right"
    assert left["role"] == "move" and left["direction"] == "left"
    assert "mirrorOf" not in right and "mirrorOf" not in left
    assert salute["role"] == "interaction" and salute["loop"] is False
    assert salute["repeatCount"] == 1 and salute["cooldownMs"] == 16000
    assert draw["role"] == "interaction" and draw["loop"] is False
    assert draw["repeatCount"] == 1 and draw["cooldownMs"] == 22000
    assert tuple(action["frameCount"] for action in (idle, right, left, salute, draw)) == FRAME_COUNTS
    for action in (idle, right, left, salute, draw):
        assert len(action["frameDurations"]) == action["frameCount"]


def test_liyingning_builder_uses_only_approved_episode187_sources():
    assert builder.ASSET_ROOT.name == "transparent"
    assert builder.ASSET_ROOT.parent.name == "rebuild-ep187-v1"
    assert builder.IDLE_SOURCE_NAMES == (
        "liyingning-ep187-idle-open-v1.png",
        "liyingning-ep187-idle-blink-v1.png",
    )
    assert builder.RIGHT_MOVE_SOURCE_NAMES == (
        "liyingning-ep187-move-right-contact-v1.png",
        "liyingning-ep187-move-right-pass-v1.png",
        "liyingning-ep187-move-right-high-v1.png",
        "liyingning-ep187-move-right-push-v1.png",
    )
    assert builder.LEFT_MOVE_SOURCE_NAMES == (
        "liyingning-ep187-move-left-contact-v1.png",
        "liyingning-ep187-move-left-pass-v1.png",
        "liyingning-ep187-move-left-high-v1.png",
        "liyingning-ep187-move-left-push-v1.png",
    )
    assert builder.SALUTE_SOURCE_NAMES == (
        "liyingning-ep187-salute-ready-v1.png",
        "liyingning-ep187-salute-join-v1.png",
        "liyingning-ep187-salute-bow-v1.png",
        "liyingning-ep187-salute-hold-v1.png",
        "liyingning-ep187-salute-recover-v1.png",
    )
    assert builder.DRAW_SABER_SOURCE_NAMES == (
        "liyingning-ep187-draw-saber-ready-v1.png",
        "liyingning-ep187-draw-saber-grip-v1.png",
        "liyingning-ep187-draw-saber-draw-v1.png",
        "liyingning-ep187-draw-saber-clear-v1.png",
        "liyingning-ep187-draw-saber-display-v1.png",
        "liyingning-ep187-draw-saber-return-v1.png",
    )
    all_names = (
        builder.IDLE_SOURCE_NAMES
        + builder.RIGHT_MOVE_SOURCE_NAMES
        + builder.LEFT_MOVE_SOURCE_NAMES
        + builder.SALUTE_SOURCE_NAMES
        + builder.DRAW_SABER_SOURCE_NAMES
    )
    assert all("glide" not in name and "saluteWithSaber" not in name for name in all_names)
    assert all((builder.ASSET_ROOT / name).is_file() for name in all_names)


def test_liyingning_atlas_has_clean_cells_and_distinct_motion():
    with Image.open(PET_ROOT / "spritesheet.webp") as source:
        assert source.size == (2304, 1040)
        assert source.mode == "RGBA"
        atlas = source.convert("RGBA")

    hashes: list[list[str]] = []
    for row, used_columns in enumerate(FRAME_COUNTS):
        row_hashes: list[str] = []
        for column in range(builder.ATLAS_COLUMNS):
            frame = _cell(atlas, row, column)
            if column >= used_columns:
                assert frame.getchannel("A").getbbox() is None
                continue
            bbox = _alpha_bbox(frame)
            assert 2 <= bbox[0] < bbox[2] <= builder.CELL_WIDTH - 2
            assert 2 <= bbox[1] < bbox[3] <= builder.FOOTLINE_Y + 1
            assert bbox[3] - bbox[1] >= 140
            row_hashes.append(_visible_hash(frame))
        hashes.append(row_hashes)

    assert hashes[1] != hashes[2]
    assert len(set(hashes[0])) >= 2
    assert len(set(hashes[1])) >= 4
    assert len(set(hashes[2])) >= 4
    assert len(set(hashes[3])) >= 5
    assert len(set(hashes[4])) >= 5

    assert hashes[3][0] == hashes[3][8] == hashes[3][9]
    assert hashes[3][1] == hashes[3][6]
    assert hashes[3][2] == hashes[3][5]
    assert hashes[3][3] == hashes[3][4]
    assert hashes[4][0] == hashes[4][9] == hashes[4][10] == hashes[4][11]
    assert hashes[4][1] == hashes[4][8]
    assert hashes[4][2] == hashes[4][7]
    assert hashes[4][3] == hashes[4][6]
    assert hashes[4][4] == hashes[4][5]


def test_liyingning_builder_reproduces_packaged_atlas_pixels():
    rebuilt = builder.build_atlas(builder.build_actions())
    with Image.open(PET_ROOT / "spritesheet.webp") as source:
        packaged = source.convert("RGBA")

    assert rebuilt.size == packaged.size
    assert _visible_hash(rebuilt) == _visible_hash(packaged)


def test_liyingning_runtime_qa_defaults_cover_the_rebuilt_pack():
    from tools import run_liyingning_runtime_qa as runtime_qa

    assert runtime_qa.DEFAULT_ACTIONS == ACTION_ORDER
    assert tuple(runtime_qa.ACTION_LABELS) == ACTION_ORDER
    assert runtime_qa.ACTION_LABELS["salute"] == "Empty-hand salute"
    assert runtime_qa.ACTION_LABELS["drawSaber"] == "Draw ice saber"


def test_liyingning_runtime_qa_self_test_reports_only_the_target_pack(capsys):
    from tools import run_liyingning_runtime_qa as runtime_qa

    assert runtime_qa.main(["--self-test"]) == 0
    report = json.loads(capsys.readouterr().out)
    assert report["ok"] is True
    assert report["pets"] == ["liyingning"]
    assert report["atlas"] == {"width": 2304, "height": 1040, "frames": 46}

from __future__ import annotations

import json
from pathlib import Path
from shutil import copytree

from PIL import Image
import pytest

from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.pet_registry import PetRegistry

from tools.pet_pipeline.align import AlignedAction, StabilizationMetrics
from tools.pet_pipeline.cli import main
from tools.pet_pipeline.pack_and_qa import pack_and_verify
from tools.pet_pipeline.spec import load_spec
from tools.pet_pipeline.workflow_helpers import stage_isolated_preview


def test_pipeline_packs_a_single_atlas_with_gaze_and_mirror(tmp_path: Path) -> None:
    spec_path = tmp_path / "pet_spec.yaml"
    spec_path.write_text(
        """id: samplePet
display_name: Sample
gaze_anchor_ratio: {x: 0.5, y: 0.3}
digit_shortcuts: {"1": greet}
cooldown_groups: {gestures: {cooldownMs: 800}}
atlas: {cell_width: 16, cell_height: 24, columns_per_row: 8, webp_lossless: true}
align: {bottom_margin_px: 4}
actions:
  idle: {label: Idle, role: idle}
  moveRight: {label: Right, role: move, direction: right, copy_from: idle, takeoff_action: greet, land_action: greet}
  moveLeft: {label: Left, role: move, direction: left, mirror_of: moveRight}
  greet: {label: Greet, role: interaction, copy_from: idle, flip_horizontal: true, autoplay_group: gestures, cooldown_ms: 500}
  gaze: {label: Gaze, role: gaze, frame_count: 16}
""",
        encoding="utf-8",
    )
    spec = load_spec(spec_path)
    frame = Image.new("RGBA", (16, 24))
    frame.paste((64, 120, 180, 255), (1, 3, 6, 19))
    metrics = StabilizationMetrics(0.0, 0.0, 0.0, 0)
    idle = AlignedAction((frame,), (), metrics, False)
    gaze = AlignedAction((frame,) * 16, (), metrics, False)

    report = pack_and_verify(spec, {
        "idle": idle,
        "moveRight": idle,
        "moveLeft": idle.mirrored(),
        "greet": idle.mirrored(),
        "gaze": gaze,
    })
    pack_dir = tmp_path / "out" / "samplePet"
    manifest = json.loads((pack_dir / "pet.json").read_text(encoding="utf-8"))
    actions = manifest["actions"]

    assert report["all_gates_pass"], report
    assert manifest["spriteVersionNumber"] == 4
    assert manifest["atlases"] == {
        "main": {"path": "spritesheet.webp", "cellWidth": 16, "cellHeight": 24}
    }
    assert manifest["gazeAnchorRatio"] == {"x": 0.5, "y": 0.3}
    assert manifest["forms"]["default"]["gazeAction"] == "gaze"
    assert manifest["digitShortcuts"] == {"1": "greet"}
    assert actions["moveRight"]["takeoffAction"] == "greet"
    assert actions["moveRight"]["landAction"] == "greet"
    assert actions["greet"]["autoplayGroup"] == "gestures"
    assert actions["greet"]["cooldownMs"] == 500
    assert not actions["gaze"]["showInMenu"]
    preview_root = tmp_path / "preview_pets"
    copytree(pack_dir, preview_root / spec.pet_id)
    registry = PetRegistry(preview_root, None, validator=AnimationCatalog.load_definition)
    snapshot, catalog = registry.refresh_with_selected(("samplePet",))
    assert not snapshot.issues
    assert dict(catalog.digit_shortcut_labels())[1] == "Greet"
    assert actions["moveLeft"]["mirrorOf"] == "moveRight"
    assert actions["moveLeft"]["layers"] == actions["moveRight"]["layers"]
    assert actions["greet"]["layers"][0]["row"] != actions["idle"]["layers"][0]["row"]
    with Image.open(pack_dir / "spritesheet.webp") as atlas:
        start_y = actions["greet"]["layers"][0]["row"] * frame.height
        packed_greet = atlas.crop((0, start_y, frame.width, start_y + frame.height))
        assert packed_greet.getchannel("A").tobytes() == idle.mirrored().frames[0].getchannel("A").tobytes()


def test_pipeline_splits_whole_actions_and_stages_every_atlas(tmp_path, repo_root, qapp):
    spec_path = tmp_path / "pet_spec.yaml"
    spec_path.write_text(
        """id: splitPet
display_name: Split
atlas:
  cell_width: 16
  cell_height: 24
  columns_per_row: 2
  max_rows_per_atlas: 3
  webp_lossless: true
align: {bottom_margin_px: 4}
actions:
  idle: {label: Idle, role: idle}
  moveRight: {label: Right, role: move, direction: right}
  moveLeft: {label: Left, role: move, direction: left, mirror_of: moveRight}
  greet: {label: Greet, role: interaction, frame_count: 3}
  greetCopy: {label: Greet again, role: interaction, copy_from: greet}
  bow: {label: Bow, role: interaction}
""",
        encoding="utf-8",
    )
    spec = load_spec(spec_path)
    frame = Image.new("RGBA", (16, 24))
    frame.paste((64, 120, 180, 255), (1, 3, 6, 19))
    metrics = StabilizationMetrics(0.0, 0.0, 0.0, 0)
    single = AlignedAction((frame,), (), metrics, False)
    multi = AlignedAction((frame,) * 3, (), metrics, False)

    report = pack_and_verify(spec, {
        "idle": single,
        "moveRight": single,
        "moveLeft": single.mirrored(),
        "greet": multi,
        "greetCopy": multi,
        "bow": single,
    })

    assert report["all_gates_pass"], report
    assert report["schema_ok"]
    pack_dir = Path(report["pack_dir"])
    manifest = json.loads((pack_dir / "pet.json").read_text(encoding="utf-8"))
    filenames = {"main": "spritesheet.webp", "main2": "spritesheet_2.webp"}
    assert {key: atlas["path"] for key, atlas in manifest["atlases"].items()} == filenames
    assert manifest["iconFrame"] == {"atlas": "main", "row": 0, "column": 0}
    layers = {
        name: (action["layers"][0]["atlas"], action["layers"][0]["row"])
        for name, action in manifest["actions"].items()
    }
    assert layers == {
        "idle": ("main", 0),
        "moveRight": ("main", 1),
        "moveLeft": ("main", 1),
        "greet": ("main2", 0),
        "greetCopy": ("main2", 0),
        "bow": ("main2", 2),
    }
    assert report["total_decoded_pixels"] == 32 * (48 + 72)
    assert report["total_atlas_bytes"] == sum(
        (pack_dir / filename).stat().st_size for filename in filenames.values()
    )
    staged = stage_isolated_preview(spec, repo_root=repo_root)
    for key, filename in filenames.items():
        atlas = report["atlases"][key]
        assert Path(atlas["path"]) == pack_dir / filename
        assert atlas["size"] == [32, 48 if key == "main" else 72]
        assert atlas["pillow_ok"] and atlas["qt_webp"]["ok"]
        assert (Path(staged["preview_pack"]) / filename).read_bytes() == (pack_dir / filename).read_bytes()
    assert staged["actions"]["greet"]["frames"] == 3


def test_default_form_requires_both_move_directions_before_writing(tmp_path: Path) -> None:
    spec_path = tmp_path / "pet_spec.yaml"
    spec_path.write_text(
        "id: samplePet\ndisplay_name: Sample\nactions: {idle: {role: idle, label: Idle}}\n",
        encoding="utf-8",
    )
    spec = load_spec(spec_path)
    with pytest.raises(ValueError, match="default form must define idle and both move directions"):
        pack_and_verify(spec, {})
    assert not spec.output_dir.exists()


def test_init_preserves_a_valid_id_that_yaml_can_parse_as_boolean(tmp_path: Path) -> None:
    run_dir = tmp_path / "run"
    assert main(["init", "--id", "on", "--name", "On: test", "--run-dir", str(run_dir)]) == 0
    spec = load_spec(run_dir / "pet_spec.yaml")
    assert spec.pet_id == "on"
    assert spec.display_name == "On: test"

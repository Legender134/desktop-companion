"""Lock the shipped packs to approved pixels and playback metadata."""

import ast
from hashlib import sha256
import json
from pathlib import Path

import pytest
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QImage

from shiyi_desktop_pet import _animation_atlas
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.models import ActionRole


# Each action includes every ordered RGBA frame, duration, loop, hold, label and weight.
# Gaze is measured separately by angle so the original implicit 16 directions also count.
GOLDEN = {
    "shiyi": (
        "4a24e1b98a4fe2ed2b0bcac1c02c7153bea15f907c305d1470dd99bdbed5b97b",
        "8a92c6ec134aefd7aaf47a727d926ccc1e0fad59721a28629dfb8d63c69cd775",
        "90df96dc0e513d863cf301a6fd38a19662abd8e89c4034cc16a2223fd914227c",
        "8ba08c7a377add70c4d6312490550ac3fbbbfaa4f33069edd42c180bbd71f21d",
    ),
    "nangongwan": (
        "03bf1a7c591c0cbddbb64ee109ea05c25dbe0444f0cebda51e5cd11da9af847a",
        "e01b6ee9f38c6486e5367b7a38cd1b9fce9244e381cf0ac72661a65524cf53a7",
        "4cc157ff3e41e37ddae0e3b64b97c4d20d26e48254e54b353bd931b51335e2b9",
        "b2bcefc4a363d412e286af3e845824d12fe31350e1ab6618275e8eadbc6ad4a2",
    ),
    "ziling": (
        "1e6f5499c2b39c7ebab6918dfe9d3a4ad796fc7cccd21b5303eaebd6d4754443",
        "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
        "8787529a66061bed003a82773949da4d570cecfefaff647d56bdb5f26af57934",
        "7b47dd728b4c95c194c4405e20b7207b854caaff44fdb60d337c4c35fdf89216",
    ),
    "songyu": (
        "df823a571f4e19ca21f303ecb3581e80ac05655741991e6c376f154006b72a3a",
        "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
        "ca5e78ff1a2740396e5ad3da596dd9b6a66f8e7cc43ac8a4e4c74f0c798a6b86",
        "592b5aff4892767239c73c8aad1f3bf3d781991f9d41a5fb1451204107d26750",
    ),
}


def digest(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return sha256(data.encode("utf-8")).hexdigest()


def pixels(image):
    assert image.format() == QImage.Format.Format_RGBA8888
    return sha256(image.constBits()).hexdigest()


@pytest.mark.parametrize("pet_id", GOLDEN)
def test_shipped_pixels_timing_shortcuts_and_resident_cache(pet_id, monkeypatch):
    loaded = []
    decode = _animation_atlas._decode_atlas_image

    def record(atlas, dimensions):
        loaded.append(atlas.key)
        return decode(atlas, dimensions)

    monkeypatch.setattr(_animation_atlas, "_decode_atlas_image", record)
    catalog = AnimationCatalog.load_pet(pet_id)
    assert catalog.icon_atlas == ("main" if pet_id == "ziling" else "character")
    assert loaded == [catalog.icon_atlas]
    actions = {}
    for action_id in catalog.action_ids:
        action = catalog.definition(action_id)
        spec = catalog.spec(action_id)
        layer, = action.layers
        previous_reads = len(loaded)
        frames = catalog.rendered_frames(action_id, "full")
        assert loaded[previous_reads:] in ([], [layer.atlas_id])
        assert all(frame.image is frame.body_image for frame in frames)
        if pet_id == "ziling":
            assert all(frame.anchor == QPoint(192, 492) for frame in frames)
            assert all(frame.body_rect == QRect(0, 0, 384, 496) for frame in frames)
        assert len(catalog._rendered_actions) <= 4
        if action.role is not ActionRole.GAZE:
            actions[str(action_id)] = {
                "pixels": [pixels(frame.image) for frame in frames],
                "durations": list(spec.durations), "loops": spec.loops, "hold_ms": spec.hold_ms,
                "label": action.label, "weight": action.autoplay_weight,
            }
    assert set(loaded) == set(catalog._atlas_definitions)
    assert len(catalog._rendered_actions) <= 4
    gaze = {str(angle): pixels(catalog.look_frame_for(catalog.default_form, angle).image)
            for angle in catalog.look_degrees}
    assert (digest(actions), digest(gaze), pixels(catalog.icon_image()),
            digest(catalog.digit_shortcut_labels())) == GOLDEN[pet_id]


def test_single_manifest_contract_and_version_independent_runtime(repo_root):
    assert [p.name for p in (repo_root / "schemas").glob("pet-pack*.schema.json")] == [
        "pet-pack.schema.json"
    ]
    root = repo_root / "src/shiyi_desktop_pet"
    assert not (root / "_pet_manifest_legacy.py").exists()
    assert not (root / "_animation_grid.py").exists()
    retired = {"PetStateDefinition", "_active_state", "_state_phase", "start_state", "advance_active_state"}
    for path in sorted(root.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            name = getattr(node, "attr", None) or getattr(node, "id", None) or getattr(node, "name", None)
            assert name not in retired, (path.name, name)
            if isinstance(node, (ast.If, ast.IfExp, ast.While, ast.Match, ast.comprehension)):
                conditions = node.ifs if isinstance(node, ast.comprehension) else [
                    node.subject if isinstance(node, ast.Match) else node.test
                ]
                for condition in conditions:
                    source = ast.unparse(condition)
                    assert "sprite_version" not in source, (path.name, source)
                    if path.stem not in {"_pet_manifest", "pet_registry"}:
                        assert "spriteVersionNumber" not in source, (path.name, source)

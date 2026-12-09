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


# Each action includes every ordered premultiplied RGBA frame, duration, loop, hold,
# label and weight. Pixel hashes come from premultiplying the approved straight RGBA frames.
# Gaze is measured separately by angle so the original implicit 16 directions also count.
GOLDEN = {
    "shiyi": (
        "46353dead99b883fac1dff31bbe01f1b2e28525b6729a70e9dd865c9b46df953",
        "8a6efcec87bbf3e6f8aa75f94e1968f82cdaeaaa5a011020cb76d7711a626a8c",
        "b4ab390769d4110c8665eb7cae04578b128a4fbc5553e5334cdf1b23a09652f4",
        "8ba08c7a377add70c4d6312490550ac3fbbbfaa4f33069edd42c180bbd71f21d",
    ),
    "nangongwan": (
        "9fb88edc893668f6acf84294179d17deb355fe6ed79d1c0579603820b2ba5684",
        "b26049b3aca37bc7a1338c73dc143f9c822ff2a48335248e74c221d3fc605943",
        "49da24130d65bedd56a94ed36538b75342beb85f9682908d10005d4be6dc8d6f",
        "b2bcefc4a363d412e286af3e845824d12fe31350e1ab6618275e8eadbc6ad4a2",
    ),
    "ziling": (
        "27f7c5fbe0f654fbb4a2d2aba2d408706c65981c1ca9d13d9d854c7683963b3b",
        "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
        "03125f518bd6f995fdd4536a1ca14defd693364d789c0d768ac5861d918eeb06",
        "7b47dd728b4c95c194c4405e20b7207b854caaff44fdb60d337c4c35fdf89216",
    ),
    "songyu": (
        "160bb168eb65e8dbc67d44c12820973a6980e4b9daf85524f69cdc0161f3c6b2",
        "44136fa355b3678a1146ad16f7e8649e94fb4fc21fe77e8310c060f61caaff8a",
        "dd1b28f366a5f47712541ca0755f34757afd217cf9a26dfe2f15e2dbdfd0aea9",
        "592b5aff4892767239c73c8aad1f3bf3d781991f9d41a5fb1451204107d26750",
    ),
}


def digest(value):
    data = json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True)
    return sha256(data.encode("utf-8")).hexdigest()


def pixels(image):
    assert image.format() == QImage.Format.Format_ARGB32_Premultiplied
    rgba = image.convertToFormat(QImage.Format.Format_RGBA8888_Premultiplied)
    return sha256(rgba.constBits()).hexdigest()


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

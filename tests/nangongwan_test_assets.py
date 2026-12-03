"""Inputs shared by the historical Nangong Wan production tool tests."""

from __future__ import annotations

from collections.abc import Iterable
from hashlib import sha256
import json
import os
from pathlib import Path
import shutil

from PIL import Image, ImageDraw
import pytest

from tools.archives.nangongwan import nangongwan_action_showcase_v2 as showcase
from tools.archives.nangongwan import render_nangongwan_action_showcase_v2 as renderer
from tools.archives.nangongwan.render_nangongwan_rooftop_making_of import V9_ARCHIVED_MANIFEST


REPO_ROOT = Path(__file__).resolve().parents[1]
ARCHIVED_PET_MANIFEST = REPO_ROOT / V9_ARCHIVED_MANIFEST
V9_PREVIEW = Path(
    "work/nangongwan-moonlit-rooftop-history/"
    "03-persistent-rooftop-revisions/render-history-v2-v9/preview-sequence-v9.json"
)


def require_historical_files(paths: Iterable[Path]) -> None:
    paths = tuple(paths)
    missing = [path for path in paths if not path.exists() and not path.is_symlink()]
    if missing and len(missing) == len(paths):
        pytest.skip(f"historical Nangong Wan input is absent: {missing[0]}")
    assert not missing, f"incomplete Nangong Wan historical inputs: {missing}"
    assert all(path.is_file() for path in paths), "historical inputs must be files"


def historical_checkout_root() -> Path:
    override = os.environ.get("NANGONGWAN_HISTORY_ROOT")
    root = Path(override or REPO_ROOT).resolve()
    assert root.is_dir(), f"NANGONGWAN_HISTORY_ROOT is missing: {root}"
    if override:
        assert renderer._history(root).is_dir(), f"Nangong Wan history is missing below: {root}"
    return root


@pytest.fixture(scope="module")
def historical_showcase_background_and_sources() -> tuple[Path, Path]:
    root = historical_checkout_root()
    history = renderer._history(root)
    sources = tuple(history / name for name, _, _ in renderer._SOURCE_HASHES)
    if any(path.exists() or path.is_symlink() for path in sources):
        require_historical_files(sources)

    override = os.environ.get("NANGONGWAN_SHOWCASE_BACKGROUND")
    if override:
        background = Path(override)
        assert background.is_file(), f"NANGONGWAN_SHOWCASE_BACKGROUND is missing: {background}"
    else:
        background = root / "work/nangongwan-action-showcase-450px/background.png"
        require_historical_files((background,))
    showcase._verified_background_pixels(background)
    require_historical_files(sources)
    return root, background


def write_json(path: Path, document: object) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(document, ensure_ascii=False), encoding="utf-8")


def v9_preview_document(pet: dict) -> dict:
    state = pet["states"]["moonlitRooftop"]
    sequence = [
        state["enterAction"],
        *(item["action"] for item in state["residentActions"]),
        state["exitAction"],
    ]
    ranges = {}
    cursor = duration = 0
    for action_id in sequence:
        action = pet["actions"][action_id]
        frame_count = action["frameCount"]
        ranges[action_id] = (cursor, cursor + frame_count)
        cursor += frame_count
        duration += sum(action.get("frameDurations") or [action["frameMs"]] * frame_count)
    return {
        "sequence": sequence,
        "frameCount": cursor,
        "durationMs": duration,
        "clipFrameRanges": ranges,
    }


@pytest.fixture(scope="module")
def rooftop_v9_root(tmp_path_factory: pytest.TempPathFactory) -> Path:
    root = tmp_path_factory.mktemp("rooftop-v9")
    manifest = root / V9_ARCHIVED_MANIFEST
    manifest.parent.mkdir(parents=True)
    shutil.copy2(ARCHIVED_PET_MANIFEST, manifest)
    pet = json.loads(manifest.read_text(encoding="utf-8"))
    write_json(root / V9_PREVIEW, v9_preview_document(pet))
    return root


def _write_actions(path: Path, actions: dict[str, dict], *, standalone: bool = False) -> None:
    frame_index = 0
    for action in actions.values():
        action["row"], action["startColumn"] = divmod(frame_index, 16)
        frame_index += action["frameCount"]
    encoded = next(iter(actions.values())) if standalone else {"actions": actions}
    write_json(path, encoded)
    atlas = Image.new("RGBA", (16 * 192, ((frame_index + 15) // 16) * 208))
    draw = ImageDraw.Draw(atlas)
    for index in range(frame_index):
        row, column = divmod(index, 16)
        x, y = column * 192, row * 208
        color = 90 + index % 12 * 6
        draw.rectangle((x + 12, y + 12, x + 179, y + 195), fill=(color, color // 2, 90, 255))
    filename = "standing-chestnut-10frames.webp" if standalone else "spritesheet.webp"
    atlas.save(path.with_name(filename), lossless=True)


@pytest.fixture(scope="module")
def synthetic_showcase_files(
    tmp_path_factory: pytest.TempPathFactory
) -> tuple[Path, Path, str, tuple[tuple[str, str, str], ...]]:
    root = tmp_path_factory.mktemp("showcase")
    history = renderer._history(root)
    manifest = root / V9_ARCHIVED_MANIFEST
    manifest.parent.mkdir(parents=True)
    shutil.copy2(ARCHIVED_PET_MANIFEST, manifest)
    pet = json.loads(manifest.read_text(encoding="utf-8"))
    preview = v9_preview_document(pet)
    write_json(root / V9_PREVIEW, preview)
    variants = history / "04-moon-background-variants"
    archived_actions = pet["actions"]
    _write_actions(
        variants / "01-small-moon-current/pet.json",
        {name: archived_actions[name].copy() for name in ("idle", *preview["sequence"])},
    )
    for variant in ("02-full-circle-184", "03-cropped-disc-232", "04-full-frame-moon-surface"):
        _write_actions(
            variants / variant / "pet.json",
            {"rooftopChestnut": archived_actions["rooftopChestnut"].copy()},
        )
    _write_actions(
        history / "01-cinematic-36f-v2.4.1/pet.json",
        {"moonlitChestnut": {"frameCount": 36, "frameMs": 250}},
    )
    _write_actions(
        history / "02-anchored-48f-v1/complete-archive/pet.json",
        {"moonlitChestnut": {"frameCount": 48, "frameMs": 200}},
    )
    _write_actions(
        history / "06-standing-chestnut-easter-egg/action.json",
        {"tasteCake": {"id": "tasteCake", "frameCount": 10, "frameMs": 200}},
        standalone=True,
    )
    background = root / "background.png"
    Image.linear_gradient("L").resize(showcase.FRAME_SIZE).convert("RGB").save(background)
    hashes = tuple(
        (name, sha256((history / name).read_bytes()).hexdigest(), role)
        for name, _, role in renderer._SOURCE_HASHES
    )
    return root, background, sha256(background.read_bytes()).hexdigest(), hashes


@pytest.fixture
def synthetic_showcase_inputs(
    synthetic_showcase_files, monkeypatch: pytest.MonkeyPatch
) -> tuple[Path, Path]:
    root, background, background_hash, source_hashes = synthetic_showcase_files
    monkeypatch.setattr(showcase, "BACKGROUND_SHA256", background_hash)
    monkeypatch.setattr(renderer, "BACKGROUND_SHA256", background_hash)
    monkeypatch.setattr(renderer, "_SOURCE_HASHES", source_hashes)
    return root, background

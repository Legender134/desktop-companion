"""Verify lazy WebP decode, resource limits, and sequential pack validation."""

from dataclasses import replace
import json
from pathlib import Path
from threading import Event, get_ident

import pytest
from PIL import Image
from PySide6.QtCore import QRect
from PySide6.QtGui import QColor, QImage, QImageReader

from shiyi_desktop_pet import _animation_atlas as atlas_runtime, _animation_layers
from shiyi_desktop_pet import animation_catalog as catalog_module
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app_cli import run_self_test
from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, SurfaceCache
from shiyi_desktop_pet.models import PetAtlasDefinition
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.ui.previews import _ink_bounds

from pack_support import body_layer, dynamic_manifest, write_manifest


def _small_pack(
    root: Path,
    keys: tuple[str, ...],
    pet_id: str = "lazyPack",
    *,
    suffixes: tuple[str, ...] = ("One", "Two"),
) -> Path:
    manifest = dynamic_manifest(pet_id)
    manifest["atlases"] = {
        key: {"path": f"{key}.webp", "cellWidth": 1, "cellHeight": 1}
        for key in keys
    }
    for key in keys[1:]:
        for suffix in suffixes:
            layer = dict(body_layer(0), atlas=key, anchorX=0, anchorY=0)
            manifest["actions"][key + suffix] = {
                "role": "interaction",
                "label": key + suffix,
                "frameCount": 1,
                "frameMs": 100,
                "layers": [layer],
            }
    directory = write_manifest(root, manifest)
    for index, key in enumerate(keys):
        image = QImage(8, 4, QImage.Format.Format_RGBA8888)
        image.fill(QColor(127, index % 256, 159))
        image.setPixelColor(7, 0, QColor(0, 0, 0, 0))
        assert image.save(str(directory / f"{key}.webp"), "WEBP", 100)
    return directory


def _track_decodes(monkeypatch):
    decoded = []
    original = atlas_runtime._decode_atlas_image

    def record(atlas, dimensions):
        decoded.append(atlas.key)
        return original(atlas, dimensions)

    monkeypatch.setattr(atlas_runtime, "_decode_atlas_image", record)
    return decoded


def test_alpha8_cell_scan_ignores_adjacent_cells_and_scanline_padding(tmp_path):
    atlas = PetAtlasDefinition("character", tmp_path / "character.webp", 3, 4)
    image = QImage(9, 8, QImage.Format.Format_RGBA8888)
    image.fill(QColor(60, 90, 120, 0))
    image.setPixelColor(2, 3, QColor(10, 20, 30, 1))
    image.setPixelColor(6, 4, QColor(40, 50, 60, 255))

    alpha_image = image.convertToFormat(QImage.Format.Format_Alpha8)
    stride = alpha_image.bytesPerLine()
    assert stride > image.width()
    alpha = alpha_image.bits()
    for y in range(image.height()):
        alpha[y * stride + image.width():(y + 1) * stride] = b"\xff" * (stride - image.width())

    for row in range(2):
        for column in range(3):
            cell = image.copy(column * 3, row * 4, 3, 4)
            assert atlas_runtime._has_visible_pixel(alpha, stride, atlas, row, column) == any(
                cell.constBits()[3::4]
            )


def test_catalog_reuses_previously_inspected_atlas_geometry(tmp_path, monkeypatch):
    directory = _small_pack(tmp_path, ("character", "extra"))
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    inspection = atlas_runtime._inspect_atlases(definition, "character")

    def unexpected_inspection(*args):
        pytest.fail("catalog inspected an already-validated atlas header")

    monkeypatch.setattr(atlas_runtime, "_inspect_atlases", unexpected_inspection)
    catalog = AnimationCatalog.load_definition(definition, inspected_atlases=inspection)
    assert not catalog.icon_image().isNull()
    assert not catalog.rendered_frame("extraOne", 0).image.isNull()


def test_scanning_another_pack_releases_first_atlas_but_preserves_previews(tmp_path):
    _small_pack(tmp_path, ("character",), "first")
    _small_pack(tmp_path, ("character",), "second")
    catalogs = []

    def validate(definition):
        if catalogs:
            assert catalogs[0]._atlas_cache._pixel_count == 0
        catalog = AnimationCatalog.load_definition(definition)
        catalogs.append(catalog)
        return catalog

    registry = PetRegistry(tmp_path, None, validator=validate)
    snapshot, selected = registry.refresh_with_selected(("first",))
    assert selected is catalogs[0]
    assert snapshot.issues == ()
    for pet_id in ("first", "second"):
        assert not snapshot.previews.get(pet_id).avatar.isNull()
    assert not selected.rendered_frame("rest", 0).image.isNull()


def test_self_test_checks_every_frame_without_materializing_whole_actions(tmp_path, monkeypatch):
    directory = _small_pack(tmp_path, ("character", "extra"))
    catalog = AnimationCatalog.load_definition(PetRegistry._load_definition(directory, is_bundled=False))
    visited = []
    render = catalog.rendered_frame

    def frame(action, index):
        visited.append((action, index))
        return render(action, index)

    monkeypatch.setattr(catalog, "rendered_frames", lambda *args: pytest.fail("batch render"))
    monkeypatch.setattr(catalog, "rendered_frame", frame)
    assert run_self_test(lambda: catalog)["ok"]
    assert visited == [
        (action, index) for action in catalog.action_ids for index in range(catalog.spec(action).frame_count)
    ]


def test_scan_decodes_only_icon_and_lru_keeps_rendered_cell(tmp_path, monkeypatch):
    _small_pack(tmp_path, ("character", "first", "second"))
    monkeypatch.setattr(atlas_runtime, "_ATLAS_CACHE_PIXELS", 64)
    decoded = _track_decodes(monkeypatch)
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)

    snapshot, catalog = registry.refresh_with_selected(("lazyPack",))
    assert snapshot.issues == ()
    assert decoded == ["character"]
    assert not catalog.icon_image().isNull()

    first = catalog.rendered_frames("firstOne")[0].image
    before = first.pixelColor(0, 0)
    catalog.rendered_frames("rest")  # Touch the icon atlas to make it most recent.
    catalog.rendered_frames("secondOne")
    assert decoded == ["character", "first", "second"]
    assert list(catalog._atlas_cache._images) == ["character", "second"]
    assert catalog._atlas_cache._pixel_count == 64
    assert first.pixelColor(0, 0) == before

    catalog.rendered_frames("firstTwo")
    assert decoded == ["character", "first", "second", "first"]
    assert list(catalog._atlas_cache._images) == ["second", "first"]
    assert catalog._atlas_cache._pixel_count == 64
    assert first.pixelColor(0, 0) == before


def test_full_validation_visits_unreferenced_atlas_and_leaves_cache_empty(tmp_path, monkeypatch):
    directory = _small_pack(tmp_path, ("character", "first", "second"))
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    definition = replace(
        definition,
        actions=tuple(action for action in definition.actions if not action.key.startswith("second")),
    )
    decoded = _track_decodes(monkeypatch)
    catalog = AnimationCatalog.load_definition(definition)

    assert decoded == ["character"]
    catalog.validate_atlases()
    assert decoded == ["character", "character", "first", "second"]
    assert not catalog._atlas_cache._images
    assert catalog._atlas_cache._pixel_count == 0


def test_payload_corruption_fails_on_decode_and_deep_validation(tmp_path):
    directory = _small_pack(tmp_path, ("character", "broken"))
    broken = directory / "broken.webp"
    webp = broken.read_bytes()
    assert webp[12:16] == b"VP8L"
    broken.write_bytes(webp[:25] + bytes(len(webp) - 25))
    assert QImageReader(str(broken), b"webp").size().width() == 8

    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    snapshot, catalog = registry.refresh_with_selected(("lazyPack",))
    assert snapshot.issues == ()
    with pytest.raises(atlas_runtime.AtlasFrameError, match="atlas broken could not be decoded") as failed:
        catalog.rendered_frame("brokenOne", 0)
    assert failed.value.atlas_id == "broken"
    assert type(failed.value.__cause__) is ValueError
    assert "broken" not in catalog._atlas_cache._images
    with pytest.raises(ValueError, match="atlas broken could not be decoded"):
        catalog.validate_atlases()


@pytest.mark.parametrize("damage", ("non-webp", "truncated", "missing"))
def test_scan_rejects_bad_secondary_atlas_headers_before_any_decode(tmp_path, monkeypatch, damage):
    directory = _small_pack(tmp_path, ("character", "broken"))
    broken = directory / "broken.webp"
    if damage == "missing":
        broken.unlink()
    else:
        broken.write_bytes(b"not a WebP" if damage == "non-webp" else broken.read_bytes()[:-4])
    decoded = _track_decodes(monkeypatch)
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    snapshot = registry.refresh()
    assert snapshot.pets == ()
    assert len(snapshot.issues) == 1
    assert "broken" in snapshot.issues[0].message
    assert not decoded


def test_512_atlases_are_accepted_and_513_are_rejected(tmp_path, monkeypatch):
    decoded = _track_decodes(monkeypatch)
    accepted = tmp_path / "accepted"
    rejected = tmp_path / "rejected"
    keys = ("character", *(f"extra{index}" for index in range(511)))
    _small_pack(accepted, keys, suffixes=())
    _small_pack(rejected, (*keys, "tooMany"), suffixes=())

    accepted_snapshot = PetRegistry(accepted, None, validator=AnimationCatalog.load_definition).refresh()
    assert accepted_snapshot.issues == ()
    assert len(accepted_snapshot.pets[0].atlases) == 512
    assert decoded == ["character"]
    rejected_snapshot = PetRegistry(rejected, None, validator=AnimationCatalog.load_definition).refresh()
    assert rejected_snapshot.pets == ()
    assert "1 through 512" in rejected_snapshot.issues[0].message
    assert decoded == ["character"]


def _resize_lossless_header(path: Path, width: int, height: int) -> None:
    # Small real file with changed VP8L metadata for a budget check only.
    webp = path.read_bytes()
    assert webp[12:16] == b"VP8L" and webp[20] == 0x2F
    header = (width - 1) | ((height - 1) << 14) | (1 << 28)
    path.write_bytes(webp[:21] + header.to_bytes(4, "little") + webp[25:])


def test_header_budget_accepts_48_billion_pixels_without_decoding_them(tmp_path, monkeypatch):
    keys = ("character", *(f"extra{index}" for index in range(189)))
    directory = _small_pack(tmp_path, keys, suffixes=())
    # 187 × 256,000,000 plus the two smaller atlases and icon total 48,000,000,000.
    for key in keys[1:-2]:
        _resize_lossless_header(directory / f"{key}.webp", 16_000, 16_000)
    _resize_lossless_header(directory / f"{keys[-2]}.webp", 10_000, 12_799)
    last = directory / f"{keys[-1]}.webp"
    _resize_lossless_header(last, 8, 1_246)
    decoded = _track_decodes(monkeypatch)
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)

    snapshot, catalog = registry.refresh_with_selected(("lazyPack",))
    assert snapshot.issues == ()
    total = sum(w * h for w, h in catalog._atlas_dimensions.values())
    assert total == 48_000_000_000
    assert decoded == ["character"]

    _resize_lossless_header(last, 8, 1_247)
    rejected = registry.refresh()
    assert rejected.pets == ()
    assert "48,000,000,000 decoded pixels" in rejected.issues[0].message
    assert decoded == ["character"]


def test_single_atlas_pixel_limit_and_both_dimension_checks(tmp_path, monkeypatch):
    directory = _small_pack(tmp_path, ("character", "wide"))
    wide = directory / "wide.webp"
    decoded = _track_decodes(monkeypatch)
    registry = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition)
    _resize_lossless_header(wide, 16_100, 16_100)

    too_many_pixels = registry.refresh()
    assert "256,000,000 decoded pixels" in too_many_pixels.issues[0].message
    assert not decoded

    monkeypatch.setattr(atlas_runtime, "_MAX_ATLAS_DIMENSION", 8)
    _resize_lossless_header(wide, 6, 9)
    too_tall = registry.refresh()
    assert "8 pixels per side" in too_tall.issues[0].message
    _resize_lossless_header(wide, 9, 6)
    too_wide = registry.refresh()
    assert "8 pixels per side" in too_wide.issues[0].message
    assert not decoded


def test_lazy_decode_rechecks_atlas_dimensions_on_the_open_file(tmp_path):
    directory = _small_pack(tmp_path, ("character", "modified"))
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    catalog = AnimationCatalog.load_definition(definition)
    _resize_lossless_header(directory / "modified.webp", 4, 8)

    with pytest.raises(ValueError, match="dimensions changed since loading"):
        catalog.rendered_frames("modifiedOne")
    assert "modified" not in catalog._atlas_cache._images


def test_checked_image_temporarily_expands_qt_allocation_limit(tmp_path, monkeypatch):
    path = tmp_path / "atlas.webp"
    image = QImage(768, 512, QImage.Format.Format_RGBA8888)
    image.fill(QColor(0, 0, 0, 0))
    image.setPixelColor(0, 0, QColor(11, 22, 33, 155))
    assert image.save(str(path), "WEBP", 100)
    del image
    lock_limits = []

    class RecordingLock:
        def __enter__(self):
            lock_limits.append(("enter", QImageReader.allocationLimit()))

        def __exit__(self, *_args):
            lock_limits.append(("exit", QImageReader.allocationLimit()))

    monkeypatch.setattr(atlas_runtime, "_QT_DECODE_LOCK", RecordingLock())
    previous_limit = QImageReader.allocationLimit()
    QImageReader.setAllocationLimit(1)
    try:
        atlas = PetAtlasDefinition("atlas", path, 1, 1)
        loaded = atlas_runtime._decode_atlas_image(atlas, (768, 512))
        assert loaded.pixelColor(0, 0).alpha() == 155
        assert QImageReader.allocationLimit() == 1
        assert lock_limits == [("enter", 1), ("exit", 1)]
    finally:
        QImageReader.setAllocationLimit(previous_limit)


def test_row_strip_within_qt_limit_decodes_without_serializing(tmp_path, monkeypatch):
    directory = _small_pack(tmp_path, ("character",))
    path = directory / "character.webp"
    atlas = PetAtlasDefinition("character", path, 1, 4, (path,))

    class ForbiddenLock:
        def __enter__(self):
            pytest.fail("A strip within Qt's allocation limit acquired the decode lock")

    monkeypatch.setattr(atlas_runtime, "_QT_DECODE_LOCK", ForbiddenLock())
    previous_limit = QImageReader.allocationLimit()
    QImageReader.setAllocationLimit(1)
    try:
        image = atlas_runtime._decode_webp_path_image(path, atlas, "character[row 0]", (8, 4))
    finally:
        QImageReader.setAllocationLimit(previous_limit)
    assert image.format() == QImage.Format.Format_ARGB32_Premultiplied
    assert image.pixelColor(0, 0).alpha() == 255 and image.pixelColor(7, 0).alpha() == 0


@pytest.mark.parametrize("image_format", [QImage.Format.Format_RGBA8888, QImage.Format.Format_ARGB32_Premultiplied])
def test_ink_bounds_finds_faint_alpha_and_ignores_stride_padding(image_format):
    image = QImage(7, 5, image_format)
    image.fill(0)
    assert _ink_bounds(image).isEmpty()
    image.setPixelColor(5, 1, QColor(30, 40, 50, 1))
    image.setPixelColor(2, 3, QColor(80, 90, 100, 255))
    assert _ink_bounds(image) == QRect(2, 1, 4, 3)


def _long_clip(directory: Path, *effect_atlases: str):
    manifest_path = directory / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    body = dict(body_layer(0), anchorX=0, anchorY=0, frameMap=[i % 7 for i in range(512)])
    manifest["actions"]["longClip"] = {
        "role": "interaction",
        "label": "Long clip",
        "frameCount": 512,
        "frameMs": 100,
        "layers": [
            body,
            *(
                dict(body, atlas=key, hitTest=False, offsetX=offset, optionalInSimplified=True)
                for offset, key in enumerate(effect_atlases, 1)
            ),
        ],
    }
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    return AnimationCatalog.load_definition(PetRegistry._load_definition(directory, is_bundled=False))


def test_indexed_renderer_composes_only_requested_frames_with_a_pixel_budget(tmp_path, monkeypatch):
    catalog = _long_clip(_small_pack(tmp_path, ("character",)))
    decoded = _track_decodes(monkeypatch)
    monkeypatch.setattr(catalog_module, "_RENDERED_FRAME_CACHE_PIXELS", 2)
    composed = []
    original = catalog._compose_frame

    def record(action, index, quality):
        composed.append(index)
        return original(action, index, quality)

    monkeypatch.setattr(catalog, "_compose_frame", record)
    final = catalog.rendered_frame("longClip", 511)
    catalog.rendered_frame("longClip", 10)
    assert catalog.rendered_frame("longClip", 511).identity == final.identity
    catalog.rendered_frame("longClip", 11)
    catalog.rendered_frame("longClip", 10)
    assert composed == [511, 10, 511, 11, 10]
    assert not decoded
    assert not catalog._rendered_actions
    assert catalog._prefetched_chunk is None
    assert catalog._rendered_frame_pixels == 0
    with pytest.raises(IndexError, match="outside action"):
        catalog.rendered_frame("longClip", 512)

    batch = catalog.rendered_frames("longClip")
    assert len(batch) == 512
    assert final.identity == batch[511].identity
    assert final.image == batch[511].image
    assert catalog.rendered_frame("longClip", 511) is batch[511]


def test_frame_preloader_prioritizes_current_frame_and_returns_sized_surface(qtbot, tmp_path):
    catalog = _long_clip(_small_pack(tmp_path, ("character",)))
    preloader = AsyncAtlasPreloader(prepare_window_mask=True)
    entered, resume = Event(), Event()
    rendered = []

    def block_initial_work():
        entered.set()
        assert resume.wait(3)

    def render(index):
        rendered.append((index, get_ident()))
        return catalog.preload_frame("longClip", index)

    upcoming = catalog.frame_request_key("longClip", 10)
    current = catalog.frame_request_key("longClip", 4)
    try:
        preloader.request(block_initial_work, None)
        assert entered.wait(3)
        preloader.request_frame(upcoming, lambda: render(10), 300, 1.5)
        preloader.request_frame(current, lambda: render(4), 300, 1.5, urgent=True)
        assert preloader.ready_frame(current, 300, 1.5) is None
        resume.set()
        qtbot.waitUntil(lambda: preloader.ready_frame(upcoming, 300, 1.5) is not None)
        frame, surface, mask = preloader.ready_frame(current, 300, 1.5)
        assert [index for index, _ in rendered] == [4, 10]
        assert all(thread != get_ident() for _, thread in rendered)
        assert frame.identity == current and frame.cacheable
        assert surface.format() == QImage.Format.Format_ARGB32_Premultiplied
        assert surface.width() == surface.height() == 5 and surface.devicePixelRatio() == 1.5
        assert mask is not None and mask.width() == mask.height() == 3 and mask.depth() == 1
        assert preloader.surface_cache.bytes_used >= 2 * (surface.sizeInBytes() + mask.sizeInBytes())
        assert not catalog._rendered_frame_cache
        assert catalog.upcoming_frame_indices("longClip", 510, loop=True, lookahead_frames=3) == (511, 0, 1)
        assert catalog.upcoming_frame_indices("longClip", 510, loop=False, lookahead_frames=3) == (511,)
    finally:
        resume.set()
        preloader.shutdown()


def test_surface_cache_evicts_streaming_frames_before_resident_loops():
    image = QImage(2, 2, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(0)
    cache = SurfaceCache(max_bytes=image.sizeInBytes() * 2)
    assert cache.put("idle", 300, 1.0, image, resident=True)
    for index in range(480):
        assert cache.put(index, 300, 1.0, image)
    assert cache.get("idle", 300, 1.0) is image
    assert cache.get(0, 300, 1.0) is None
    assert cache.get(479, 300, 1.0) is image
    assert len(cache) == 2 and cache.bytes_used == 2 * image.sizeInBytes()


def test_two_active_atlases_reuse_the_raw_cache_without_prefetch(tmp_path, monkeypatch):
    decoded = _track_decodes(monkeypatch)
    catalog = _long_clip(_small_pack(tmp_path, ("character", "fxOne")), "fxOne")
    full_frame = catalog.rendered_frame("longClip", 511)
    for index in range(12):
        catalog.rendered_frame("longClip", index)

    assert decoded == ["character", "fxOne"]
    assert list(catalog._atlas_cache._images) == ["character", "fxOne"]
    assert catalog._prefetched_chunk is None
    assert full_frame.image.width() == 2
    assert full_frame.body_image.width() == 1


def test_spilled_layers_prefetch_a_pixel_bounded_group_and_reuse_resident_atlases(tmp_path, monkeypatch):
    decoded = _track_decodes(monkeypatch)
    monkeypatch.setattr(_animation_layers, "_PREFETCH_MAX_PIXELS", 9)
    catalog = _long_clip(
        _small_pack(tmp_path, ("character", "fxOne", "fxTwo")), "fxOne", "fxTwo"
    )
    original = catalog._compose_frame
    composed = []

    def record(action, index, quality):
        composed.append(index)
        return original(action, index, quality)

    monkeypatch.setattr(catalog, "_compose_frame", record)
    first = catalog.rendered_frame("longClip", 0)
    assert composed == [0]
    assert decoded == ["character", "fxOne", "fxTwo"]
    assert list(catalog._atlas_cache._images) == ["fxOne", "fxTwo"]
    assert catalog._prefetched_chunk[1:3] == (0, 3)
    assert sum(len(cells) for cells in catalog._prefetched_chunk[3].values()) == 9
    catalog.rendered_frame("longClip", 1)
    catalog.rendered_frame("longClip", 2)
    assert composed == [0, 1, 2]
    assert decoded == ["character", "fxOne", "fxTwo"]

    catalog.rendered_frame("longClip", 3)
    assert composed == [0, 1, 2, 3]
    assert decoded == ["character", "fxOne", "fxTwo", "character"]
    assert catalog._prefetched_chunk[1:3] == (3, 6)
    simple = catalog.rendered_frame("longClip", 3, "simplified")
    assert decoded == ["character", "fxOne", "fxTwo", "character"]
    assert simple.image.width() == first.body_image.width() == 1

    icon = catalog.icon_image()
    catalog.rendered_frames("rest")
    assert catalog._rendered_actions
    catalog.clear_frame_cache()
    assert catalog.icon_image() == icon
    assert not catalog._atlas_cache._images
    assert not catalog._rendered_frame_cache
    assert not catalog._rendered_actions
    assert catalog._prefetched_chunk is None
    assert first.image.width() == 3
    assert catalog.rendered_frame("longClip", 0).image == first.image


def test_registry_rejects_animated_webp_before_any_atlas_decode(tmp_path, monkeypatch):
    decoded = _track_decodes(monkeypatch)
    directory = _small_pack(tmp_path, ("character", "animated"))
    first = Image.new("RGBA", (8, 4), (40, 80, 120, 200))
    second = Image.new("RGBA", (8, 4), (60, 100, 140, 180))
    first.save(
        directory / "animated.webp",
        format="WEBP",
        save_all=True,
        append_images=[second],
        duration=[90, 110],
        lossless=True,
    )
    snapshot = PetRegistry(tmp_path, None, validator=AnimationCatalog.load_definition).refresh()
    assert snapshot.pets == ()
    assert "animated must be a still WebP" in snapshot.issues[0].message
    assert decoded == []


def test_only_overlay_exclusive_action_can_use_invisible_body_cells(tmp_path):
    directory = _small_pack(tmp_path, ("character", "fx"))
    manifest_path = directory / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["actions"]["fxOne"]["layers"][0]["startColumn"] = 7
    manifest["formTransitionEffect"] = {"action": "fxOne", "swapFrame": 0}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    exclusive = AnimationCatalog.load_definition(PetRegistry._load_definition(directory, is_bundled=False))
    assert exclusive.rendered_frame("fxOne", 0).image.pixelColor(0, 0).alpha() == 0

    manifest["forms"]["default"]["interactionActions"].append("fxOne")
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    shared = AnimationCatalog.load_definition(PetRegistry._load_definition(directory, is_bundled=False))
    with pytest.raises(atlas_runtime.AtlasFrameError, match="body cell at row 0 column 7 is empty"):
        shared.rendered_frame("fxOne", 0)

def test_full_sheets_and_strips_share_one_budget_and_single_flight(tmp_path, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event

    directory = _small_pack(tmp_path, ("character", "strip"))
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    whole, strip = definition.atlases
    strip = replace(strip, cell_height=4, row_strips=(strip.path,))
    definition = replace(definition, atlases=(whole, strip))
    cache = atlas_runtime._AtlasCache(definition, "character", inspected_atlases=(
        {"character": (8, 4), "strip": (8, 4)}, {"character": set(), "strip": {(0, 0)}},
    ))
    monkeypatch.setattr(atlas_runtime, "_ATLAS_CACHE_PIXELS", 32)
    cache.preload("character")
    entered, resume = Event(), Event()
    reads, scans = [], []
    read_strip, scan = cache._read_strip, atlas_runtime._has_visible_pixel

    def decode(key, row):
        reads.append((key, row))
        entered.set()
        assert resume.wait(3)
        return read_strip(key, row)

    def count_scans(*args):
        scans.append(1)
        return scan(*args)

    monkeypatch.setattr(cache, "_read_strip", decode)
    monkeypatch.setattr(atlas_runtime, "_has_visible_pixel", count_scans)
    with ThreadPoolExecutor(2) as workers:
        preload = workers.submit(cache.preload_row, "strip", 0)
        assert entered.wait(3) and cache.is_resident("character")
        cell = workers.submit(cache.cell, "strip", 0, 0)
        resume.set()
        preload.result(3)
        assert not cell.result(3).isNull()
    assert reads == [("strip", 0)] and scans == [1]
    assert cache._pixel_count == 32 and not cache.is_resident("character")
    cache.preload("character")
    scans.clear()
    cache.preload_row("strip", 0)
    assert scans == [] and cache._pixel_count == 32


def test_layer_canvas_rejected_before_allocation(tmp_path, monkeypatch):
    catalog = _long_clip(_small_pack(tmp_path, ("character", "fxOne")), "fxOne")
    monkeypatch.setattr(_animation_layers, "_MAX_ATLAS_DIMENSION", 1)
    with pytest.raises(atlas_runtime.AtlasFrameError, match="layer canvas"):
        catalog.rendered_frame("longClip", 0)

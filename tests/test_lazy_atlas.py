"""Verify lazy WebP decode, resource limits, and sequential pack validation."""

from dataclasses import replace
import json
from pathlib import Path
from threading import Event, get_ident

import pytest
from PIL import Image
from PySide6.QtCore import QPoint, QRect
from PySide6.QtGui import QColor, QImage, QImageReader

from shiyi_desktop_pet import _animation_atlas as atlas_runtime, _animation_layers
from shiyi_desktop_pet import animation_catalog as catalog_module
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app_cli import run_self_test
from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, PreloadCancelled, SurfaceCache
from shiyi_desktop_pet.models import PetAtlasDefinition, RenderedFrame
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


def test_parallel_strip_workers_detach_barrier_waits_for_all_active_jobs():
    preloader = AsyncAtlasPreloader(strip_workers=2)
    started_a, started_b = Event(), Event()
    release_a, release_b = Event(), Event()
    try:
        preloader.request_lookahead("strip-a", lambda: (started_a.set(), release_a.wait(3)))
        preloader.request_lookahead("strip-b", lambda: (started_b.set(), release_b.wait(3)))
        assert started_a.wait(3) and started_b.wait(3)
        barrier = preloader.detach()
        assert barrier is not None and not barrier.is_set()
        release_a.set()
        assert not barrier.wait(0.05)
        release_b.set()
        assert barrier.wait(3)
    finally:
        release_a.set()
        release_b.set()
        preloader.shutdown()


def test_compact_surface_frame_matches_native_scale_and_rehydrates(tmp_path):
    from shiyi_desktop_pet.async_preloader import scale_surface

    catalog = _long_clip(_small_pack(tmp_path, ("character",)))
    native = catalog.rendered_frame("longClip", 0)
    compact = catalog.preload_frame("longClip", 0, scale_percent=300, screen_dpr=1.5)
    expected = scale_surface(native, 300, 1.5)
    assert compact.image == expected
    assert compact.body_image is compact.image
    assert compact.native_size == (native.image.width(), native.image.height())
    rehydrated = catalog.rehydrate_frame(compact)
    assert rehydrated.image == native.image
    assert rehydrated.native_size is None


def test_preloader_prune_frames_discards_stale_behind_playhead(qtbot, tmp_path):
    catalog = _long_clip(_small_pack(tmp_path, ("character",)))
    preloader = AsyncAtlasPreloader()
    entered, resume = Event(), Event()
    rendered = []

    def block():
        entered.set()
        resume.wait(3)

    def render(index):
        rendered.append(index)
        return catalog.preload_frame("longClip", index, scale_percent=200, screen_dpr=1.0)

    k1 = catalog.frame_request_key("longClip", 1)
    k2 = catalog.frame_request_key("longClip", 2)
    k3 = catalog.frame_request_key("longClip", 3)
    try:
        preloader.request(block, None)
        assert entered.wait(3)
        preloader.request_frame(k1, lambda: render(1), 200, 1.0)
        preloader.request_frame(k2, lambda: render(2), 200, 1.0)
        preloader.request_frame(k3, lambda: render(3), 200, 1.0)
        preloader.prune_frames((k2, k3), 200, 1.0)
        resume.set()
        qtbot.waitUntil(lambda: preloader.ready_frame(k3, 200, 1.0) is not None)
        assert rendered == [2, 3]
    finally:
        resume.set()
        preloader.shutdown()


def test_surface_cache_contains_ready_preserves_lru_and_demotes_stale_resident(tmp_path):
    catalog = _long_clip(_small_pack(tmp_path, ("character",)))
    base = catalog.rendered_frame("longClip", 0)
    im = QImage(16, 16, QImage.Format.Format_ARGB32_Premultiplied)  # 1024 bytes
    im.fill(0)
    frame = replace(base, image=im, body_image=im)

    cache = SurfaceCache(max_bytes=4096)
    for i in range(4):
        assert cache.put(f"f{i}", 100, 1.0, im, frame=frame)
    # Non-mutating contains_ready must NOT promote f0 to MRU.
    assert cache.contains_ready("f0", 100, 1.0)
    assert cache.put("f4", 100, 1.0, im, frame=frame)
    assert not cache.contains_ready("f0", 100, 1.0)
    assert [k[0] for k in cache._stream.keys()] == ["f1", "f2", "f3", "f4"]

    # Resident IDLE priority=2 survives MOVE priority=1 when hitting 65% resident cap.
    cache2 = SurfaceCache(max_bytes=4096)
    assert cache2.put("idle0", 100, 1.0, im, frame=frame, resident=True, priority=2, tag=("f1", "full"))
    assert cache2.put("move0", 100, 1.0, im, frame=frame, resident=True, priority=1, tag=("f1", "full"))
    assert cache2.put("idle1", 100, 1.0, im, frame=frame, resident=True, priority=2, tag=("f1", "full"))
    assert ("idle0", 100, 1000, False) in cache2._resident
    assert ("idle1", 100, 1000, False) in cache2._resident
    assert ("move0", 100, 1000, False) in cache2._stream

    # Demoting stale scales moves old resident entries to eviction front of _stream.
    demoted = cache2.demote_resident_except(scale_percent=150, screen_dpr=1.0)
    assert demoted == 2 and cache2.resident_bytes == 0


def test_strip_batch_propagates_atlas_frame_error_and_single_flight_race(qtbot, tmp_path):
    from concurrent.futures import ThreadPoolExecutor

    s0 = tmp_path / "r0.webp"
    s1 = tmp_path / "r1.webp"
    img = QImage(32, 8, QImage.Format.Format_RGBA8888)
    img.fill(QColor(50, 100, 150, 255))
    img.setPixelColor(0, 0, QColor(0, 0, 0, 0))
    assert img.save(str(s0), "WEBP", 100)
    assert img.save(str(s1), "WEBP", 100)

    from shiyi_desktop_pet.models import (
        ActionRole, AnimationSpec, PetActionDefinition, PetActionLayerDefinition,
        PetDefinition, PetFormDefinition,
    )

    atlas = PetAtlasDefinition("main", s0, 8, 8, (s0, s1))
    spec = AnimationSpec(row=0, frame_count=8, frame_ms=16, loops=None)
    layer = PetActionLayerDefinition("main", 0, 0, 4, 8, hit_test=True)
    idle = PetActionDefinition("idle", "idle", "Idle", 10, spec, ActionRole.IDLE, layers=(layer,))
    form = PetFormDefinition("default", "Default", "idle", None, None, None, "idle", ())
    defn = PetDefinition(
        "stripErr", "StripErr", "", tmp_path / "pet.json", False, (0, 0),
        (idle,), (atlas,), (form,), "default", pixel_ratio=3.0,
    )
    catalog = AnimationCatalog.load_definition(defn)

    # 1) Single-flight: transient owner + resident joiner decodes only once and caches for resident.
    catalog._atlas_cache.clear()
    reads = []
    orig_read = catalog._atlas_cache._read_strip
    entered, release = Event(), Event()

    def slow_read(key, row):
        reads.append((key, row))
        if len(reads) == 1:
            entered.set()
            assert release.wait(3)
        return orig_read(key, row)

    catalog._atlas_cache._read_strip = slow_read
    try:
        with ThreadPoolExecutor(2) as pool:
            f1 = pool.submit(catalog._atlas_cache.decode_strip_transient, "main", 0)
            assert entered.wait(3)
            f2 = pool.submit(lambda: (
                catalog._atlas_cache.preload_row("main", 0),
                catalog._atlas_cache.read_cell_scaled("main", 0, 0, 4, 4),
            ))
            release.set()
            f1.result(3)
            f2.result(3)
        assert reads == [("main", 0)]
        assert catalog._atlas_cache.is_cell_resident("main", 0)
    finally:
        catalog._atlas_cache._read_strip = orig_read

    # 2) Corrupted row 1: no double-wrapping on single-flight failure, and strip batch emits frameFailed.
    raw = s1.read_bytes()
    s1.write_bytes(raw[:25] + bytes(len(raw) - 25))
    catalog._atlas_cache.clear()
    with pytest.raises(atlas_runtime.AtlasFrameError) as exc_info:
        catalog._atlas_cache.decode_strip_transient("main", 1)
    assert type(exc_info.value.__cause__) is ValueError

    preloader = AsyncAtlasPreloader(strip_workers=2)
    failed = []
    preloader.frameFailed.connect(lambda g, k, e: failed.append((g, k, e)))
    try:
        idents = catalog.row_frame_identities("idle", "main", 1, "full")
        preloader.request_strip_batch(
            ("k", 1),
            lambda is_cur, on_frm: catalog.decode_strip_batch(
                "idle", "main", 1, 100, 1.0, "full", is_current=is_cur, on_frame=on_frm
            ),
            100,
            1.0,
            frame_identities=idents,
            stream_publish=True,
        )
        qtbot.waitUntil(lambda: len(failed) >= 1)
        assert isinstance(failed[0][2], atlas_runtime.AtlasFrameError)
        with pytest.raises(atlas_runtime.AtlasFrameError):
            preloader.ready_frame(idents[0], 100, 1.0)
    finally:
        preloader.shutdown()
        s1.write_bytes(raw)


def test_retarget_bounce_lifo_overflow_and_decode_budget_semaphore(qtbot):
    import threading
    import time

    # 1) Scale bounce 100 -> 150 -> 100 clears stale strip_queue jobs instead of dropping v3.
    preloader = AsyncAtlasPreloader(strip_workers=1)
    hold, go = Event(), Event()
    executed = []
    try:
        preloader.request_lookahead("blocker", lambda: (hold.set(), go.wait(3)))
        assert hold.wait(3)
        key = ("cat", "idle", "full", "main", 0, 100, 1000)
        preloader.request_strip_batch(key, lambda ic: (executed.append("v1"), [])[1], 100, 1.0)
        preloader.retarget(150, 1.0)
        preloader.retarget(100, 1.0)
        preloader.request_strip_batch(key, lambda ic: (executed.append("v3"), [])[1], 100, 1.0)
        # Overflow drops farthest (last=True), preserving earlier queued jobs.
        for i in range(20):
            preloader.request_strip_batch(
                ("extra", i),
                lambda ic, idx=i: (executed.append(idx), [])[1],
                100,
                1.0,
            )
        go.set()
        qtbot.waitUntil(lambda: "v3" in executed)
        assert "v1" not in executed
        assert 0 in executed and 19 not in executed
    finally:
        go.set()
        preloader.shutdown()

    # 2) Byte semaphore gates concurrent decodes (200 budget / 100 per strip -> max 2 concurrent).
    gated = AsyncAtlasPreloader(strip_workers=4, decode_budget_bytes=200)
    lock = threading.Lock()
    active = 0
    peak = 0
    done = 0
    try:
        def work(ic, on_frm):
            nonlocal active, peak, done
            with lock:
                active += 1
                peak = max(peak, active)
            time.sleep(0.05)
            with lock:
                active -= 1
                done += 1

        for i in range(4):
            gated.request_strip_batch(
                ("wide", i), work, 100, 1.0, decode_bytes=100, stream_publish=True
            )
        qtbot.waitUntil(lambda: done == 4)
        assert peak <= 2
    finally:
        gated.shutdown()


def test_body_only_rehydrates_and_scale_strip_cell_bounds_and_validate_clears_verified(tmp_path, monkeypatch):
    catalog = _long_clip(_small_pack(tmp_path, ("character",)))
    native = catalog.rendered_frame("longClip", 0)
    compact = catalog.preload_frame("longClip", 0, scale_percent=300, screen_dpr=1.5)
    cleaned = compact.body_only()
    rehydrated = catalog.rehydrate_frame(cleaned)
    assert rehydrated.image == native.body_image
    assert rehydrated.native_size is None

    # Out-of-bounds column on multi-row sheet must not wrap into next row via strided view.
    sheet = QImage(8, 8, QImage.Format.Format_ARGB32_Premultiplied)
    sheet.fill(QColor(10, 20, 30, 255))
    atlas = PetAtlasDefinition("s", tmp_path / "s.webp", 4, 4)
    out = atlas_runtime._AtlasCache.scale_strip_cell(sheet, atlas, 0, 2, 2, 2)
    assert out.isNull() or out.width() <= 2

    # _AtlasCache.clear() clears _verified_rows so validate() re-runs alpha verification.
    s0 = tmp_path / "v0.webp"
    img = QImage(8, 4, QImage.Format.Format_RGBA8888)
    img.fill(QColor(80, 90, 100, 255))
    img.setPixelColor(7, 0, QColor(0, 0, 0, 0))
    assert img.save(str(s0), "WEBP", 100)
    defn = PetRegistry._load_definition(_small_pack(tmp_path / "vpack", ("character",)), is_bundled=False)
    strip_atlas = replace(defn.atlases[0], cell_height=4, row_strips=(s0,))
    cache = atlas_runtime._AtlasCache(
        replace(defn, atlases=(strip_atlas,)),
        "character",
        inspected_atlases=({"character": (8, 4)}, {"character": {(0, 0)}}),
    )
    scans = []
    orig_scan = atlas_runtime._has_visible_pixel
    monkeypatch.setattr(atlas_runtime, "_has_visible_pixel", lambda *a: (scans.append(1), orig_scan(*a))[1])
    cache.preload_row("character", 0)
    assert len(scans) == 2
    cache.validate()
    assert len(scans) == 4


def test_opening_strip_batch_never_deadlocks_on_retarget_and_prune_drops_stale(qtbot, monkeypatch):
    import threading

    from shiyi_desktop_pet import async_preloader

    # 1) Memory limits depend on host RAM.
    monkeypatch.setattr(async_preloader, "_system_memory_bytes", lambda: 16 * 1024**3)
    assert async_preloader._default_decode_budget_bytes() == 800 * 1024 * 1024
    assert async_preloader._default_surface_cache_bytes() == 896 * 1024 * 1024
    monkeypatch.setattr(async_preloader, "_system_memory_bytes", lambda: 12 * 1024**3)
    assert async_preloader._default_decode_budget_bytes() == 544 * 1024 * 1024
    monkeypatch.setattr(async_preloader, "_system_memory_bytes", lambda: 8 * 1024**3)
    assert async_preloader._default_decode_budget_bytes() == 384 * 1024 * 1024

    # 2) request_opening_strip_batch MUST emit preloadFinished even if retarget() and
    #    surface_cache.clear() invalidate target_version/epoch while queued or active.
    preloader = AsyncAtlasPreloader(strip_workers=1)
    hold, go = Event(), Event()
    opened = []
    preloader.preloadFinished.connect(lambda g, p, e: opened.append((g, p, e)))
    try:
        current_after_retarget = []

        def open_strip(is_current, on_frame):
            hold.set()
            go.wait(3)
            current_after_retarget.append(is_current())

        gen = preloader.request_opening_strip_batch(
            ("open", 0),
            open_strip,
            "open-payload",
            100,
            1.0,
        )
        assert hold.wait(3)
        preloader.retarget(200, 1.0)
        preloader.surface_cache.clear()
        preloader.cancel_strip_work()
        # Even a conflicting non-opening batch on the same key must not drop the opening notification.
        preloader.request_strip_batch(("open", 0), lambda ic: [], 200, 1.0)
        go.set()
        qtbot.waitUntil(lambda: len(opened) == 1)
        assert opened[0][:2] == (gen, "open-payload")
        assert isinstance(opened[0][2], PreloadCancelled)
        qtbot.waitUntil(lambda: bool(current_after_retarget))
        assert current_after_retarget == [False]
        assert len(opened) == 1
    finally:
        go.set()
        preloader.shutdown()

    # 3) prune_strip_batches aborts queued/waiting stale strips BEFORE decode, keeps pinned jobs,
    #    and never discards an already-decoding strip after it paid WebP decode cost.
    pruner = AsyncAtlasPreloader(strip_workers=2, decode_budget_bytes=100)
    busy, release = Event(), Event()
    ran = []
    holder_still_current = []
    lock = threading.Lock()
    try:
        def hold_budget(ic, on_frm):
            busy.set()
            release.wait(3)
            with lock:
                holder_still_current.append(ic())
                ran.append("holder")

        pruner.request_strip_batch(
            ("row", 0), hold_budget, 100, 1.0, decode_bytes=100, stream_publish=True
        )
        assert busy.wait(3)
        pruner.request_strip_batch(
            ("row", 1), lambda ic, on_frm: ran.append("stale"), 100, 1.0, decode_bytes=100, stream_publish=True
        )
        pruner.request_strip_batch(
            ("row", 2), lambda ic, on_frm: ran.append("keep"), 100, 1.0, decode_bytes=100, stream_publish=True
        )
        pruner.request_strip_batch(
            ("prefetch", 0),
            lambda ic, on_frm: ran.append("pinned"),
            100,
            1.0,
            decode_bytes=100,
            stream_publish=True,
            pinned=True,
        )
        pruner.prune_strip_batches([("row", 2)])
        release.set()
        qtbot.waitUntil(lambda: "holder" in ran and "keep" in ran and "pinned" in ran)
        assert holder_still_current == [True]
        assert "stale" not in ran
    finally:
        release.set()
        pruner.shutdown()


def test_opening_strip_gives_first_lookahead_exclusive_decode_runway(qtbot):
    preloader = AsyncAtlasPreloader()
    worker_count = preloader._max_strip_workers
    opening_started, finish_decode, finish_scaling = Event(), Event(), Event()
    finish_successor_decode = Event()
    release_background = Event()
    background_started = [Event() for _ in range(worker_count + 1)]
    finished = []
    preloader.preloadFinished.connect(lambda *args: finished.append(args))
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), "opening")

    def open_row(is_current, on_frame, on_decoded):
        opening_started.set()
        assert finish_decode.wait(3)
        assert is_current()
        on_decoded()
        assert on_frame("opening", frame, image)
        assert finish_scaling.wait(3)
        assert on_frame("last-opening-cell", frame, image)

    def lookahead(index, on_decoded):
        background_started[index].set()
        if index == 0:
            assert finish_successor_decode.wait(3)
        on_decoded()
        release_background.wait(3)

    try:
        generation = preloader.request_opening_strip_batch(
            "row0", open_row, "clip", 100, 1.0,
            opening_identity="opening", stagger_decode=True,
        )
        assert opening_started.wait(3)
        preloader.cancel_strip_work()
        for index in range(worker_count + 1):
            preloader.request_strip_batch(
                f"row{index + 1}", lambda _, __, on_decoded, i=index: lookahead(i, on_decoded),
                100, 1.0, stagger_decode=True,
            )
        qtbot.wait(50)
        assert not any(event.is_set() for event in background_started)
        finish_decode.set()
        assert background_started[0].wait(3)
        assert not background_started[1].wait(0.05) and not any(
            event.is_set() for event in background_started[2:]
        )
        qtbot.waitUntil(lambda: preloader.ready_frame("opening", 100, 1.0) is not None)
        assert finished == []
        finish_scaling.set()
        qtbot.waitUntil(lambda: bool(finished))
        assert finished == [(generation, "clip", None)]
        assert preloader.ready_frame("last-opening-cell", 100, 1.0) is not None
        assert not background_started[1].wait(0.05)
        finish_successor_decode.set()
        assert all(event.wait(3) for event in background_started[1:worker_count])
        assert not background_started[worker_count].is_set()
        release_background.set()
        assert background_started[worker_count].wait(3)
    finally:
        finish_decode.set()
        finish_scaling.set()
        finish_successor_decode.set()
        release_background.set()
        preloader.shutdown()


@pytest.mark.parametrize("supersede", [False, True], ids=["cancel", "supersede"])
def test_superseding_opening_releases_its_blocked_lookahead_successor(qtbot, supersede):
    preloader = AsyncAtlasPreloader()
    finish_opening_decode, finish_opening_scale, finish_successor = Event(), Event(), Event()
    successor_started, tail_started = Event(), Event()
    new_opening_started, finish_new_decode = Event(), Event()
    finished = []
    preloader.preloadFinished.connect(lambda *args: finished.append(args))
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), ("opening",))

    def opening(_, on_frame, on_decoded):
        assert finish_opening_decode.wait(3)
        on_decoded()
        assert finish_opening_scale.wait(3)
        on_frame("old", frame, image)

    def successor(_, __, on_decoded):
        successor_started.set()
        assert finish_successor.wait(3)
        on_decoded()

    def replacement(_, on_frame, on_decoded):
        new_opening_started.set()
        assert finish_new_decode.wait(3)
        on_decoded()
        assert on_frame("new", frame, image)

    try:
        generation = preloader.request_opening_strip_batch(
            "row0", opening, "old", 100, 1.0, stagger_decode=True, opening_identity="old",
        )
        preloader.request_strip_batch("row1", successor, 100, 1.0, pinned=True, stagger_decode=True)
        preloader.request_strip_batch(
            "row2", lambda _, __, on_decoded: (on_decoded(), tail_started.set()),
            100, 1.0, pinned=True, stagger_decode=True,
        )
        finish_opening_decode.set()
        assert successor_started.wait(3)
        assert not tail_started.wait(0.05)
        if supersede:
            preloader.request_opening_strip_batch(
                "other0", replacement, "new", 100, 1.0, stagger_decode=True, opening_identity="new",
            )
            finish_opening_scale.set()
            assert new_opening_started.wait(3)
            assert not tail_started.wait(0.05)
            finish_new_decode.set()
        else:
            preloader.cancel_opening()
            finish_opening_scale.set()
        assert tail_started.wait(3) and not finish_successor.is_set()
        expected_count = 2 if supersede else 1
        qtbot.waitUntil(lambda: len(finished) == expected_count)
        assert finished[0][:2] == (generation, "old")
        assert isinstance(finished[0][2], PreloadCancelled)
        assert preloader.ready_frame("old", 100, 1.0) is None
        if supersede:
            assert finished[1] == (generation, "new", None)
    finally:
        finish_opening_decode.set()
        finish_opening_scale.set()
        finish_successor.set()
        finish_new_decode.set()
        preloader.shutdown()


@pytest.mark.parametrize("queued", [False, True], ids=["inflight", "queued"])
def test_opening_strip_joins_matching_pinned_prefetch(qtbot, queued):
    preloader = AsyncAtlasPreloader(strip_workers=1)
    hold, unblock = Event(), Event()
    row_started, allow_publish = Event(), Event()
    following = Event()
    finished = []
    preloader.preloadFinished.connect(lambda *args: finished.append(args))
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), "first")
    calls = []

    def travel_row(is_current, on_frame, on_decoded):
        calls.append("prefetch")
        row_started.set()
        assert allow_publish.wait(3)
        assert is_current()
        on_decoded()
        assert on_frame("first", frame, image)

    try:
        if queued:
            preloader.request_lookahead("takeoff", lambda: (hold.set(), unblock.wait(3)))
            assert hold.wait(3)
        preloader.request_strip_batch("travel0", travel_row, 100, 1.0, pinned=True, stagger_decode=True)
        preloader.request_strip_batch("travel1", lambda _: following.set(), 100, 1.0, pinned=True)
        if not queued:
            assert row_started.wait(3)
        preloader.cancel_strip_work()
        generation = preloader.request_opening_strip_batch(
            "travel0", lambda *_: calls.append("duplicate"), "travel", 100, 1.0, opening_identity="first"
        )
        assert row_started.wait(3)
        allow_publish.set()
        qtbot.waitUntil(lambda: bool(finished))
        assert finished == [(generation, "travel", None)]
        assert preloader.ready_frame("first", 100, 1.0) is not None
        assert calls == ["prefetch"]
        unblock.set()
        assert following.wait(3)
    finally:
        unblock.set()
        allow_publish.set()
        preloader.shutdown()


@pytest.mark.parametrize("publish_other", [False, True])
def test_opening_strip_requires_its_exact_frame(qtbot, publish_other):
    preloader = AsyncAtlasPreloader()
    finished = []
    preloader.preloadFinished.connect(lambda *args: finished.append(args))
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), "other")

    def open_row(is_current, on_frame):
        if publish_other:
            on_frame("other", frame, image)

    try:
        generation = preloader.request_opening_strip_batch(
            "row0", open_row, "clip", 100, 1.0, opening_identity="opening"
        )
        qtbot.waitUntil(lambda: bool(finished))
        assert len(finished) == 1 and finished[0][:2] == (generation, "clip")
        assert isinstance(finished[0][2], PreloadCancelled)
        assert preloader.ready_frame("opening", 100, 1.0) is None
        assert (preloader.ready_frame("other", 100, 1.0) is not None) == publish_other
    finally:
        preloader.shutdown()


def test_cancel_notifies_queued_opening_without_running_its_decode(qtbot):
    preloader = AsyncAtlasPreloader()
    blocked, release, drained = Event(), Event(), Event()
    finished = []
    decoded = []
    preloader.preloadFinished.connect(lambda *args: finished.append(args))

    def hold_priority_worker():
        blocked.set()
        release.wait(3)

    try:
        preloader.request_frame("urgent", hold_priority_worker, 100, 1.0, urgent=True)
        assert blocked.wait(3)
        generation = preloader.request_opening_strip_batch(
            "row0", lambda *_: decoded.append("stale"), "clip", 100, 1.0,
        )
        assert preloader.cancel() > generation
        qtbot.waitUntil(lambda: bool(finished))
        assert len(finished) == 1 and finished[0][:2] == (generation, "clip")
        assert isinstance(finished[0][2], PreloadCancelled)
        preloader.request_frame("drain", drained.set, 100, 1.0, urgent=True)
        release.set()
        assert drained.wait(3)
        assert decoded == [] and len(finished) == 1
    finally:
        release.set()
        preloader.shutdown()


def test_surface_cache_keeps_capped_and_uncapped_ready_frames_separate():
    cache = SurfaceCache(max_bytes=4096)
    for cap_to_native, size in ((True, 4), (False, 8)):
        image = QImage(size, size, QImage.Format.Format_ARGB32_Premultiplied)
        image.fill(QColor("red"))
        frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), "cell")
        assert cache.put("cell", 100, 2.0, image, frame=frame, cap_to_native=cap_to_native)
        assert cache.contains_ready("cell", 100, 2.0, cap_to_native=cap_to_native)
    assert cache.get("cell", 100, 2.0, cap_to_native=True).width() == 4
    assert cache.get("cell", 100, 2.0, cap_to_native=False).width() == 8


@pytest.mark.parametrize("strip_opening", [False, True], ids=["frame", "strip"])
def test_cancel_opening_releases_lookahead_and_keeps_pinned_prefetch(qtbot, strip_opening):
    preloader = AsyncAtlasPreloader()
    started, release, drained, prefetched = Event(), Event(), Event(), Event()
    finished = []
    strip_state = []
    preloader.preloadFinished.connect(lambda *args: finished.append(args))
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), ("opening",))

    def block():
        started.set()
        release.wait(3)

    def open_strip(is_current, on_frame, on_decoded):
        block()
        on_decoded()
        strip_state.append((is_current(), on_frame("opening", frame, image)))

    try:
        if strip_opening:
            generation = preloader.request_opening_strip_batch(
                "row0", open_strip, "stale", 100, 1.0,
                opening_identity="opening", stagger_decode=True,
            )
        else:
            generation = preloader.request(block, "stale", prescale=("opening", lambda: frame, 100, 1.0))
        assert started.wait(3)
        preloader.request_lookahead("upcoming", prefetched.set, pinned=True)
        if strip_opening:
            assert not prefetched.wait(0.05)
        preloader.cancel_opening()
        qtbot.waitUntil(lambda: bool(finished))
        assert len(finished) == 1 and finished[0][:2] == (generation, "stale")
        assert isinstance(finished[0][2], PreloadCancelled)
        assert preloader.generation == generation
        assert prefetched.wait(3)
        preloader.request_frame("drain", drained.set, 100, 1.0, urgent=True)
        release.set()
        assert drained.wait(3)
        qtbot.wait(10)
        assert preloader.ready_frame("opening", 100, 1.0) is None
        assert len(finished) == 1
        assert strip_state == ([(False, False)] if strip_opening else [])
    finally:
        release.set()
        preloader.shutdown()


def test_reused_stream_frame_can_become_resident_without_evicting_higher_priority():
    cache = SurfaceCache(max_bytes=4096)
    preloader = AsyncAtlasPreloader(surface_cache=cache)
    image = QImage(16, 16, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 16, 16), QPoint(), ("frame",))
    try:
        for identity in ("idle", "burst", "move"):
            assert cache.put(identity, 100, 2.0, image, frame=frame, cap_to_native=True)
        assert cache.put("burst", 100, 2.0, image, frame=frame, cap_to_native=False)
        expected_byte_count = cache.bytes_used
        for identity, priority in (("idle", 2), ("burst", 1), ("move", 0)):
            assert preloader.ready_frame(
                identity, 100, 2.0, cap_to_native=True, resident=True, priority=priority, tag="current"
            ) is not None
        assert tuple(cache._resident) == (("idle", 100, 2000, True), ("burst", 100, 2000, True))
        assert cache.resident_bytes == 2 * image.sizeInBytes()
        assert cache.bytes_used == expected_byte_count
        assert cache.demote_resident_except(tag_predicate=lambda tag: tag == "current") == 0
        assert cache.demote_resident_except(tag_predicate=lambda tag: tag == "next") == 2
        assert preloader.ready_frame(
            "burst", 100, 2.0, cap_to_native=True, resident=True, priority=1, tag="next"
        ) is not None
        assert tuple(cache._resident) == (("burst", 100, 2000, True),)
        assert ("burst", 100, 2000, False) in cache._stream
        assert cache.bytes_used == expected_byte_count
    finally:
        preloader.shutdown()


@pytest.mark.parametrize("strip", [False, True], ids=["frame", "strip"])
def test_frame_watch_emits_once_for_latest_exact_surface(qtbot, strip):
    preloader = AsyncAtlasPreloader()
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), ("frame",))
    ready = []
    published = Event()
    preloader.frameReady.connect(lambda *args: ready.append(args))
    try:
        preloader.retarget(100, 1.75, cap_to_native=True)
        preloader.watch_frame("old", 100, 1.75, cap_to_native=True)
        preloader.watch_frame("needed", 100, 1.75, cap_to_native=True)
        preloader.watch_frame("needed", 100, 1.75, cap_to_native=True)
        if strip:
            def row(_, on_frame):
                on_frame("old", frame, image)
                on_frame("needed", frame, image)
                on_frame("needed", frame, image)
                published.set()

            preloader.request_strip_batch(
                "row", row, 100, 1.75, cap_to_native=True, stream_publish=True,
            )
        else:
            preloader.request_frame("old", lambda: frame, 100, 1.75, cap_to_native=True)
            preloader.request_frame("needed", lambda: frame, 100, 1.75, cap_to_native=True)
            preloader.request_frame("later", published.set, 100, 1.75, cap_to_native=True)
        assert published.wait(3)
        qtbot.waitUntil(lambda: bool(ready))
        assert preloader.ready_frame("old", 100, 1.75, cap_to_native=True) is not None
        assert preloader.ready_frame("needed", 100, 1.75, cap_to_native=True) is not None
        assert ready == [(preloader.generation, ("needed", 100, 1750, True))]
    finally:
        preloader.shutdown()


@pytest.mark.parametrize("transient", [False, True], ids=["cache", "transient"])
def test_frame_watch_catches_already_published_surface(qtbot, transient):
    preloader = AsyncAtlasPreloader(surface_cache=SurfaceCache(max_bytes=16 if transient else 4096))
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), ("frame",))
    ready = []
    preloader.frameReady.connect(lambda *args: ready.append(args))
    try:
        preloader.request_frame("frame", lambda: frame, 100, 2.0, urgent=True, cap_to_native=True)
        qtbot.waitUntil(lambda: preloader.ready_frame("frame", 100, 2.0, cap_to_native=True) is not None)
        assert preloader.surface_cache.contains_ready("frame", 100, 2.0, cap_to_native=True) != transient
        preloader.watch_frame("frame", 100, 2.0)
        assert ready == []
        preloader.watch_frame("frame", 100, 2.0, cap_to_native=True)
        qtbot.waitUntil(lambda: bool(ready))
        assert ready == [(preloader.generation, ("frame", 100, 2000, True))]
    finally:
        preloader.shutdown()


@pytest.mark.parametrize("reset", ["retarget", "cancel", "cache_epoch"])
def test_frame_watch_ignores_publication_after_target_or_generation_changes(qtbot, reset):
    preloader = AsyncAtlasPreloader()
    image = QImage(4, 4, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor("red"))
    frame = RenderedFrame(image, image, QRect(0, 0, 4, 4), QPoint(), ("frame",))
    ready = []
    preloader.frameReady.connect(lambda *args: ready.append(args))
    try:
        preloader.retarget(100, 1.75)
        preloader.watch_frame("frame", 100, 1.75)
        if reset == "retarget":
            preloader.retarget(150, 1.75)
            preloader.retarget(100, 1.75)
        elif reset == "cancel":
            preloader.cancel()
        else:
            preloader.surface_cache.clear()
        preloader.request_frame("frame", lambda: frame, 100, 1.75)
        qtbot.waitUntil(lambda: preloader.ready_frame("frame", 100, 1.75) is not None)
        assert ready == []
        preloader.watch_frame("frame", 100, 1.75)
        qtbot.waitUntil(lambda: bool(ready))
        assert ready == [(preloader.generation, ("frame", 100, 1750, False))]
    finally:
        preloader.shutdown()

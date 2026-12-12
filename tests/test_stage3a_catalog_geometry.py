"""Stage 3A catalog, footprint, native presentation, and input regression contracts."""

import ctypes
import json
import sys
import sysconfig
from contextlib import nullcontext
from threading import get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import PySide6
from PySide6.QtCore import QPoint, QPointF, QRectF, Qt, qVersion
from PySide6.QtGui import QColor, QImage

from app_support import _controller
from pack_support import dynamic_atlas, dynamic_manifest, write_manifest
from shiyi_desktop_pet import _animation_atlas as atlas_runtime
from shiyi_desktop_pet import _dcomp_presenter as dcomp
from shiyi_desktop_pet import _pet_pack_files as limits
from shiyi_desktop_pet import _qt_image_workers as native_images
from shiyi_desktop_pet.addon_pack import apply_addon_pack
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import main
from shiyi_desktop_pet.async_preloader import DecodeBudgetBusy, _surface_entry_bytes
from shiyi_desktop_pet.geometry import Point, Rect, Size, clamp_position
from shiyi_desktop_pet.instance_router import DigitIntent, InstanceRouter
from shiyi_desktop_pet.pet_presentation import ScreenPlacement
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.render_resources import DecodeBudgetExceeded, PackRevision, SharedRenderResources
from shiyi_desktop_pet.settings import AppSettings
from test_multi_pet_routing import two_pets


@pytest.fixture
def wide_pack(tmp_path):
    manifest = dynamic_manifest("actor")
    manifest["pixelRatio"] = 2
    root = tmp_path / "base"
    directory = write_manifest(root, manifest)
    assert dynamic_atlas().save(str(directory / "spritesheet.webp"), "WEBP")
    base = PetRegistry._load_definition(directory, is_bundled=False)
    addon = tmp_path / "addon"
    addon.mkdir()
    layer = dict(atlas="canvas", row=0, startColumn=0, anchorX=180, anchorY=208, hitTest=True)
    action = dict(role="interaction", label="Wide", frameCount=6, frameMs=17, layers=[layer])
    names = [f"r{i}.webp" for i in range(3)]
    document = dict(schemaVersion=1, petId="actor", addonId="test-wide", category="wide-spells",
                    displayName="Wide", pixelRatio=1,
                    atlases={"canvas": dict(path=names[0], rowStrips=names, cellWidth=360, cellHeight=208)},
                    actions={"spell": action, "reflect": dict(action, mirrorOf="spell")},
                    formAdditions={"default": {"interactionActions": ["spell", "reflect"]}})
    # An opaque external effect plus a half-transparent actor tests image coordinates.
    row = QImage(720, 208, QImage.Format.Format_ARGB32_Premultiplied)
    row.fill(Qt.GlobalColor.cyan)
    for y in range(row.height()):
        for x in range(132, 180):
            row.setPixel(x, y, 0)
    for name in names:
        assert row.save(str(addon / name), "WEBP", 100)
    (addon / "addon.json").write_text(json.dumps(document), encoding="utf-8")
    return base, addon, document


def test_logical_actor_stays_at_idle_foot_for_placement_bubbles_and_zones(wide_pack, qapp, qtbot):
    base, addon, _ = wide_pack
    definition = apply_addon_pack(base, addon)
    assert definition.actions[-1].wide_canvas and not base.actions[0].wide_canvas
    catalog = AnimationCatalog(definition)
    window = PetWindow(catalog, use_window_mask=False)
    qtbot.addWidget(window)
    idle = catalog.rendered_frame("rest", 0)
    window.set_frame(idle, 100, preserve_anchor=False)
    window.move_pet(QPointF(180, 144))
    body, foot = window.body_global_rect(), window.global_anchor()
    bubble = window.visible_body_global_rect()
    placement = ScreenPlacement(qapp, lambda _: qapp.primaryScreen())
    saved = placement.save_position(body, AppSettings())
    for action, reflected in (("spell", False), ("reflect", True)):
        source = catalog.rendered_frame("spell", 0).image
        frame = catalog.make_strip_rendered_frame(action, 0, "full", source)
        window.set_frame(frame, 100, prescaled=source)
        assert window.width() == 360 and window.height() == 208
        assert window.global_anchor() == foot
        assert window._scaled_body_rect == QRectF(132, 104, 96, 104)
        assert window.body_global_rect() == body
        assert window.visible_body_global_rect() == bubble
        assert window.mask().isEmpty() and source.pixelColor(8, 120).alpha() == 255
        assert not window.body_hit_test(QPointF(8, 120))
        assert placement.save_position(window.body_global_rect(), AppSettings()) == saved
        size = window.pet_size()
        position = window.pet_position()
        assert clamp_position(Point(position.x(), position.y()), Size(size.width(), size.height()),
                              Rect(0, 0, 300, 260)) == Point(180, 144)
        inside = QPointF(156 if reflected else 204, 130)
        assert not window.body_hit_test(QPointF(360 - inside.x(), 130))
        pixel = window._body_display_pixel(inside)
        assert pixel is not None
        hit = window._capture_body_hit(inside, pixel)
        assert (hit.nx, hit.ny) == pytest.approx((0.75, 0.25))


@pytest.mark.parametrize("rect", [[10, 7, 20, 12], [0, 0, 0, 1], [-1, 0, 1, 1], [2, 0, 360, 2],
                                  [True, 0, 1, 1], [0, 0, float("nan"), 1], [1, 1]])
def test_interaction_rect_loader_and_mirroring(wide_pack, rect):
    base, addon, document = wide_pack
    document["actions"]["reflect"]["interactionRect"] = rect
    (addon / "addon.json").write_text(json.dumps(document), encoding="utf-8")
    if rect != [10, 7, 20, 12]:
        with pytest.raises(ValueError, match="interactionRect"):
            apply_addon_pack(base, addon)
        return
    catalog = AnimationCatalog(apply_addon_pack(base, addon))
    frame = catalog.rendered_frame("reflect", 0)
    assert catalog.actor_rect(frame, "default") == QRectF(330, 7, 20, 12)


def test_simplified_interaction_rect_tracks_canvas_origin_before_mirroring(tmp_path, qtbot):
    manifest = dynamic_manifest("actor")
    manifest["pixelRatio"] = 2
    action = manifest["actions"]["hello"]
    effect = dict(action["layers"][0], hitTest=False, optionalInSimplified=True, offsetX=-240, offsetY=-80)
    action["layers"].insert(0, effect)
    action["interactionRect"] = [121, 41, 10, 10]
    manifest["actions"]["reflect"] = dict(action, mirrorOf="hello")
    manifest["forms"]["default"]["interactionActions"].append("reflect")
    directory = write_manifest(tmp_path, manifest)
    assert dynamic_atlas().save(str(directory / "spritesheet.webp"), "WEBP", 100)
    catalog = AnimationCatalog(PetRegistry._load_definition(directory, is_bundled=False))
    window = PetWindow(catalog, use_window_mask=False)
    qtbot.addWidget(window)

    for action_id, full_x, simplified_x, hit_x in (("hello", 121, 1, 2.75), ("reflect", 85, 85, 93.25)):
        full = catalog.rendered_frame(action_id, 0, "full")
        assert catalog.actor_rect(full, "default") == QRectF(full_x, 41, 10, 10)
        simple = catalog.rendered_frame(action_id, 0, "simplified")
        assert catalog.actor_rect(simple, "default") == QRectF(simplified_x, 1, 10, 10)
        window.set_frame(simple, 100)
        assert window.body_hit_test(QPointF(hit_x, 2.75))


def test_first_cleanup_pose_bubble_uses_idle_property_and_never_decodes(wide_pack, qtbot, monkeypatch):
    catalog = AnimationCatalog(wide_pack[0])
    cleanup = catalog.rendered_frame("rest", 0).body_only().body_only()
    window = PetWindow(catalog, use_window_mask=False)
    qtbot.addWidget(window)
    window.set_frame(cleanup, 100, prescaled=cleanup.image)
    monkeypatch.setattr(catalog, "rendered_frame", Mock(side_effect=AssertionError("GUI decode")))
    monkeypatch.setattr(catalog, "form_for_action", lambda *args: None)
    for unresolved in (None, "missing"):
        window._form_head_ratios.clear()
        window._last_form_key = unresolved
        assert window.visible_body_global_rect().height() > 0
        assert (catalog.pet_id, catalog.idle_action) in window._form_head_ratios


def test_single_revision_for_scan_validation_new_windows_and_binding(wide_pack, monkeypatch):
    base, _, _ = wide_pack
    count = []
    original = PackRevision.from_definition.__func__

    def fingerprint(cls, definition, *args):
        count.append(definition.manifest_path)
        return original(cls, definition, *args)

    monkeypatch.setattr(PackRevision, "from_definition", classmethod(fingerprint))
    resources = SharedRenderResources()
    try:
        registry = PetRegistry(base.manifest_path.parent.parent, None, validator=AnimationCatalog.load_definition)
        registry.render_resources = resources
        snapshot, first = registry.refresh_with_selected(("actor",))
        second = registry.load_inspected_catalog(snapshot, snapshot.by_id("actor"))
        assert first.source_revision() is second.source_revision()
        assert first.pack_revision == resources.bind_catalog(second)
        assert count == [base.manifest_path]
        registry.refresh()
        assert count == [base.manifest_path, base.manifest_path]
    finally:
        resources.shutdown()


def test_single_file_limit_on_manifest_header_and_open_handle(wide_pack, monkeypatch):
    base, _, _ = wide_pack
    atlas = base.atlases[0]
    assert limits._MAX_SINGLE_ATLAS_FILE_BYTES == 256 * 1024**2
    assert limits._MAX_ATLAS_BYTES == 8192 * 1024**2
    monkeypatch.setattr(limits, "_MAX_SINGLE_ATLAS_FILE_BYTES", atlas.path.stat().st_size - 1)
    with pytest.raises(ValueError, match="encoded atlas"):
        PetRegistry._load_definition(base.manifest_path.parent, is_bundled=False)
    with pytest.raises(ValueError, match="encoded atlas"):
        atlas_runtime._inspect_webp_header(atlas.path, atlas, atlas.key)
    with pytest.raises(ValueError, match="encoded atlas"):
        with atlas_runtime._open_webp_path_reader(atlas.path, atlas.key):
            pytest.fail("oversized file reached QImageReader")


def test_expired_cell_does_not_abort_later_strip_cells(wide_pack):
    base, addon, _ = wide_pack
    catalog = AnimationCatalog(apply_addon_pack(base, addon))
    prepared = catalog.decode_strip_batch("spell", "canvas", 0, 100, 1.0, use_canonical_mirror=True,
                                        is_cell_useful=lambda index, key: index > 0)
    assert [entry[1].identity[3] for entry in prepared] == [1]
    assert prepared[0][0] == catalog.strip_surface_key("spell", 1)
    strip = catalog._atlas_definitions["canvas"].row_strips[0]
    assert catalog.strip_decode_bytes("canvas", 0) == 720 * 208 * 4 + strip.stat().st_size


def test_startup_decode_and_warmup_run_off_gui_with_exact_idle(wide_pack, qapp, monkeypatch):
    base, _, _ = wide_pack
    gui = get_ident()
    threads = []
    read = atlas_runtime._decode_webp_path_image

    def inspect(*args):
        threads.append(get_ident())
        return read(*args)

    monkeypatch.setattr(atlas_runtime, "_decode_webp_path_image", inspect)
    app, *_ = _controller(qapp, pet_registry=PetRegistry(base.manifest_path.parent.parent, None),
                          settings=AppSettings(pet_id="actor", sound_enabled=False))
    try:
        app.start()
        assert app.window.current_frame.identity == app.catalog.frame_request_key("rest", 0)
        assert threads and gui not in threads
    finally:
        app.shutdown()


@pytest.fixture
def remapped_startup(qapp, tmp_path):
    def create(mapping, *, window_factory=PetWindow, mirror=False):
        manifest = dynamic_manifest("startup")
        strips = [f"row{row}.webp" for row in range(4)]
        manifest["atlases"]["character"] = dict(
            path=strips[0], rowStrips=strips, cellWidth=8, cellHeight=8,
        )
        for action in manifest["actions"].values():
            for layer in action["layers"]:
                layer.update(anchorX=4, anchorY=8)
        idle = manifest["actions"]["rest"]
        idle["frameCount"] = len(mapping)
        idle["layers"][0]["frameMap"] = mapping
        if mirror:
            manifest["actions"]["restSource"] = dict(idle)
            idle["mirrorOf"] = "restSource"
        directory = write_manifest(tmp_path, manifest)
        for strip in strips:
            image = QImage(64, 8, QImage.Format.Format_RGBA8888)
            for col in range(8):
                for y in range(8):
                    for x in range(8):
                        image.setPixelColor(col * 8 + x, y, QColor(100, col * 25, x * 20))
                image.setPixelColor(col * 8, 0, Qt.GlobalColor.transparent)
            assert image.save(str(directory / strip), "WEBP", 100)
        return _controller(
            qapp, pet_registry=PetRegistry(tmp_path, None), window_factory=window_factory,
            settings=AppSettings(pet_id="startup", sound_enabled=False),
        )[0]

    return create


@pytest.mark.parametrize("mapping", [[3] * 2400, [3, 2, 1, 0, 4, 5] * 2], ids=["2400-to-1", "12-to-6"])
def test_v11_startup_scales_each_physical_cell_once(remapped_startup, monkeypatch, mapping):
    scale = atlas_runtime._AtlasCache.scale_strip_cell
    surfaces = []

    def record(*args, **kwargs):
        surface = scale(*args, **kwargs)
        surfaces.append(surface.cacheKey())
        return surface

    monkeypatch.setattr(atlas_runtime._AtlasCache, "scale_strip_cell", staticmethod(record))
    app = remapped_startup(mapping)
    try:
        assert len(surfaces) == len(set(surfaces)) == len(set(mapping))
        assert app.window.current_frame.identity == app.catalog.frame_request_key("rest", 0)
        assert app.render_resources.surface_cache.planned_stream_bytes == 0
        for index in range(len(mapping)):
            key = app.catalog.strip_surface_key("rest", index)
            assert app._preloader.is_frame_cached(key, app.scale_percent, app.window.devicePixelRatioF())
    finally:
        app.shutdown()


@pytest.mark.parametrize("mask_required", [False, True], ids=["win32-default", "mask-backend"])
def test_v12_startup_creates_only_required_canonical_masks(remapped_startup, monkeypatch, mask_required):
    from shiyi_desktop_pet import pet_instance

    if not mask_required and sys.platform != "win32":
        pytest.skip("Windows default window has no mask")
    masks = []
    mask_image = pet_instance.window_mask_image

    def record(*args, **kwargs):
        masks.append(get_ident())
        return mask_image(*args, **kwargs)

    monkeypatch.setattr(pet_instance, "window_mask_image", record)
    factory = (lambda catalog: PetWindow(catalog, use_window_mask=True)) if mask_required else PetWindow
    app = remapped_startup([3] * 12, window_factory=factory)
    try:
        assert app.window.uses_window_mask == mask_required
        assert len(masks) == int(mask_required)
        assert get_ident() not in masks
    finally:
        app.shutdown()


@pytest.mark.parametrize("remaining", [1055, 1056], ids=["mask-over-budget", "one-frame"])
def test_startup_warmup_accounts_for_dpr_and_mask_before_scaling(remapped_startup, monkeypatch, remaining):
    def factory(catalog):
        return PetWindow(catalog, use_window_mask=True)
    # The first logical frame refers to a nonzero column even when only one surface fits.
    app = remapped_startup([3, 0, 1, 2, 4, 5] * 2, window_factory=factory)
    reservation = object()
    cache = app.render_resources.surface_cache
    try:
        available = cache.available_planning_bytes(reservation)
        assert cache.reserve_stream_plan(reservation, {"other-opening": available - remaining}, 100, 1.0)
        assert cache.available_planning_bytes(object()) == remaining
        scaled_columns = []
        scale = atlas_runtime._AtlasCache.scale_strip_cell

        def record(strip, atlas, row, col, *args, **kwargs):
            scaled_columns.append(col)
            return scale(strip, atlas, row, col, *args, **kwargs)

        monkeypatch.setattr(atlas_runtime._AtlasCache, "scale_strip_cell", staticmethod(record))
        instance = app.primary_instance
        prepared = app._startup_media(lambda: instance._prepare_pet_media(
            instance.definition, app.settings, catalog=app.catalog, opening_dpr=2.0,
        ))
        assert prepared.idle_frame.identity == app.catalog.frame_request_key("rest", 0)
        assert prepared.idle_frame.image == app.window.current_frame.image
        if remaining == 1055:
            assert prepared.idle_surfaces is None
            assert scaled_columns == []
        else:
            warmed = prepared.idle_surfaces
            assert (warmed.scale, warmed.dpr, warmed.quality) == (100, 2.0, "full")
            assert scaled_columns == [3]
            (key, frame, surface, mask), = warmed.entries
            assert key == app.catalog.strip_surface_key("rest", 0)
            assert _surface_entry_bytes(surface, frame, mask) == remaining
    finally:
        cache.release_stream_plan(reservation)
        app.shutdown()


@pytest.mark.parametrize("error", [DecodeBudgetExceeded, DecodeBudgetBusy])
def test_startup_native_first_frame_survives_optional_decode_budget_failure(remapped_startup, monkeypatch, error):
    def reject(*args, **kwargs):
        raise error("optional warmup decode budget unavailable")

    monkeypatch.setattr(AnimationCatalog, "decode_strip_batch", reject)
    app = remapped_startup([3, 1, 2])
    try:
        first = app.window.current_frame
        assert first.identity == app.catalog.frame_request_key("rest", 0)
        assert first.image.pixelColor(7, 0) == QColor(100, 75, 140)
        assert app.render_resources.surface_cache.planned_stream_bytes == 0
    finally:
        app.shutdown()


def test_two_held_startup_preparations_share_one_surface_allowance(remapped_startup):
    def factory(catalog):
        return PetWindow(catalog, use_window_mask=True)

    app = remapped_startup([3, 1, 2] * 4, window_factory=factory)
    cache = app.render_resources.surface_cache
    reservation = object()
    remaining = 1056  # One 16 x 16 color surface and its 8 x 8 mono mask.
    try:
        available = cache.available_planning_bytes(reservation)
        assert cache.reserve_stream_plan(reservation, {"other-opening": available - remaining}, 100, 1.0)
        pet = app.primary_instance

        def prepare():
            return pet._prepare_pet_media(pet.definition, app.settings, catalog=app.catalog, opening_dpr=2.0)

        first, second = app._startup_media(lambda: (prepare(), prepare()))
        assert first.idle_surfaces is not None
        assert second.idle_surfaces is None
        assert first.idle_frame.image == second.idle_frame.image
        assert cache.available_planning_bytes(object()) == 0
        del first
        assert cache.available_planning_bytes(object()) == remaining
        retry = app._startup_media(prepare)
        assert retry.idle_surfaces is not None
    finally:
        cache.release_stream_plan(reservation)
        app.shutdown()


def test_startup_keeps_mirrored_idle_and_caches_unmirrored_physical_pixels(remapped_startup):
    app = remapped_startup([3, 1, 2] * 4, mirror=True)
    try:
        frame = app.window.current_frame
        assert frame.identity == app.catalog.frame_request_key("rest", 0)
        assert frame.canonical_x_flipped
        key = app.catalog.strip_surface_key("rest", 0)
        assert key == app.catalog.strip_surface_key("restSource", 0)
        surface = app._preloader.surface_cache.get(key, 100, app.window.devicePixelRatioF())
        assert surface.flipped(Qt.Orientation.Horizontal) == frame.image
    finally:
        app.shutdown()


def test_reused_instance_rejects_old_intent_without_per_id_history():
    router = InstanceRouter()
    for i in range(200):
        pet = SimpleNamespace(instance_id=str(i), generation=0, is_closing=False)
        router.register(pet)
        pet.generation += 20
        old = pet.generation
        router.unregister(pet.instance_id)
    pet = SimpleNamespace(instance_id="199", generation=0, is_closing=False)
    router.register(pet)
    pet.is_stale = lambda generation: generation != pet.generation
    assert pet.generation > old
    assert router.resolve_digit_intent(DigitIntent("199", old, 1)) is None
    assert all(len(value) <= 1 for value in vars(router).values() if isinstance(value, (dict, set, list)))


def test_pose_signals_coalesce_and_close_removes_input_immediately(two_pets, qtbot, monkeypatch):
    host, primary, secondary, _, _ = two_pets
    for pet in (primary, secondary):
        pet.animation_timer.stop()
        pet.gaze_timer.stop()
    publish = Mock(wraps=host.instance_router.publish_snapshot)
    monkeypatch.setattr(host.instance_router, "publish_snapshot", publish)
    for _ in range(12):
        primary.window.input_geometry_changed.emit(primary.instance_id)
        secondary.window.input_geometry_changed.emit(secondary.instance_id)
    assert publish.call_count == 0
    qtbot.waitUntil(lambda: publish.call_count > 0)
    assert publish.call_count == 1
    primary.window.input_geometry_changed.emit(primary.instance_id)
    assert host.close_instance(secondary.instance_id, persist=False)
    assert publish.call_count >= 2
    assert host.instance_router.get(secondary.instance_id) is None
    assert not host._snapshot_timer.isActive()


@pytest.mark.skipif(not hasattr(dcomp, "_com_call"), reason="Windows HWND input styles")
def test_raster_outer_vfx_changes_only_input_style_on_a_hidden_native_window():
    from ctypes import wintypes
    from shiyi_desktop_pet.pet_window import _get_exstyle, _set_raster_click_through

    api = ctypes.WinDLL("user32", use_last_error=True)
    create = api.CreateWindowExW
    create.argtypes = (wintypes.DWORD, wintypes.LPCWSTR, wintypes.LPCWSTR, wintypes.DWORD, ctypes.c_int,
                       ctypes.c_int, ctypes.c_int, ctypes.c_int, wintypes.HWND, wintypes.HMENU,
                       wintypes.HINSTANCE, wintypes.LPVOID)
    create.restype = wintypes.HWND
    destroy = api.DestroyWindow
    destroy.argtypes = (wintypes.HWND,)
    hwnd = create(0x80000, "STATIC", "", 0x80000000, 0, 0, 20, 20, None, None, None, None)
    assert hwnd
    try:
        style = _get_exstyle(hwnd, -20)
        assert _set_raster_click_through(hwnd, True)
        assert _get_exstyle(hwnd, -20) == style | 0x20
        assert _set_raster_click_through(hwnd, False)
        assert _get_exstyle(hwnd, -20) == style
    finally:
        destroy(hwnd)


@pytest.mark.skipif(not hasattr(dcomp, "_com_call"), reason="Windows COM ABI")
def test_dcomp_composition_uses_d3d11_device_and_flip_sequential(monkeypatch):
    presenter = object.__new__(dcomp.DCompPresenter)
    presenter._swapchain = ctypes.c_void_p()
    presenter._dev, presenter._dxgi_dev = ctypes.c_void_p(31), ctypes.c_void_p(42)
    presenter._factory, presenter._dcomp_visual = ctypes.c_void_p(5), ctypes.c_void_p(7)
    calls = []

    def com(interface, index, result, types, *args):
        calls.append(index)
        if index == 24:
            assert interface is presenter._factory and args[0] is presenter._dev
            desc = ctypes.cast(args[1], ctypes.POINTER(dcomp._DXGI_SWAP_CHAIN_DESC1)).contents
            assert (desc.Width, desc.Height, desc.SwapEffect, desc.AlphaMode) == (120, 80, 3, 1)
        return 0

    monkeypatch.setattr(dcomp, "_com_call", com)
    assert presenter._ensure_swapchain(120, 80)
    assert calls == [24, 15] and presenter.creation_hresult == 0
    monkeypatch.setattr(dcomp, "_com_call", lambda *args: -2147024809)
    with pytest.raises(OSError):
        presenter._ensure_swapchain(120, 80)
    assert presenter.creation_hresult == 0x80070057


@pytest.mark.skipif(
    not (sys.platform == "win32" and sysconfig.get_platform() == "win-amd64"
         and qVersion() == PySide6.__version__ == "6.11.1"),
    reason="native bridge requires Windows AMD64 with Qt and PySide 6.11.1",
)
def test_thread_friendly_qt_pixel_operations_match_pyside_byte_for_byte():
    image_operations = native_images.image_operations
    assert image_operations is not None
    assert image_operations.copy.restype is None
    assert image_operations.scale.restype is None
    source = QImage(32, 24, QImage.Format.Format_ARGB32)
    source.fill(Qt.GlobalColor.transparent)
    for y in range(24):
        for x in range(32):
            source.setPixelColor(x, y, QColor(x * 8, y * 9, x + y, (13 * x + y) % 256))
    expected = source.convertToFormat(QImage.Format.Format_ARGB32_Premultiplied)
    image_operations.premultiply(source)
    assert source == expected
    for width, height in ((32, 24), (23, 17), (13, 9), (48, 36)):
        native = image_operations.pixels(image_operations.scale, source, width, height, 0, 1)
        assert native == source.scaled(width, height, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)
    assert image_operations.pixels(image_operations.copy, source, 5, 3, 17, 13) == source.copy(5, 3, 17, 13)


@pytest.mark.parametrize("overrides", [
    {}, {"platform": "linux"}, {"arch": "win-arm64"}, {"arch": "win32"},
    {"qt": "6.11.2"}, {"pyside": "6.11.2"}, {"size": 32}, {"alignment": 4}, {"alignment": 16},
])
def test_native_qimage_bridge_loads_only_for_exact_verified_runtime_and_layout(monkeypatch, overrides):
    runtime = dict(platform="win32", arch="win-amd64", qt="6.11.1", pyside="6.11.1", size=24, alignment=8)
    runtime.update(overrides)
    monkeypatch.setattr(native_images, "sys", SimpleNamespace(platform=runtime["platform"]))
    monkeypatch.setattr(native_images, "sysconfig", SimpleNamespace(get_platform=lambda: runtime["arch"]))
    monkeypatch.setattr(native_images, "qVersion", lambda: runtime["qt"])
    monkeypatch.setattr(native_images, "pyside_version", runtime["pyside"])
    image_type = SimpleNamespace(sizeOf=lambda: runtime["size"], alignOf=lambda: runtime["alignment"])
    meta_type = Mock(return_value=image_type, Type=native_images.QMetaType.Type)
    monkeypatch.setattr(native_images, "QMetaType", meta_type)
    load_dll = Mock()
    monkeypatch.setattr(native_images.ctypes, "CDLL", load_dll)

    bridge = native_images._load()
    if overrides:
        assert bridge is None
        load_dll.assert_not_called()
    else:
        load_dll.assert_called_once()
        assert bridge is not None
        assert (ctypes.sizeof(bridge.storage), ctypes.alignment(bridge.storage)) == (24, 8)


@pytest.mark.parametrize("failure", ["activate", "copy", "smooth scale"])
def test_self_test_fails_when_supported_native_image_bridge_missing_or_corrupt(monkeypatch, failure):
    def pixels(method, image, *args):
        if method == "copy" and failure == "smooth scale":
            return image.copy(*args)
        return QImage()

    bridge = None if failure == "activate" else SimpleNamespace(copy="copy", scale="scale", pixels=pixels)
    monkeypatch.setattr(native_images, "_verified_runtime", lambda: True)
    monkeypatch.setattr(native_images, "image_operations", bridge)
    factory, output = Mock(), []
    assert main(["--self-test"], catalog_factory=factory, stdout_writer=output.append) == 1
    report = json.loads(output[0])
    assert report["ok"] is False
    assert "native QImage bridge" in report["error"] and failure in report["error"]
    factory.assert_not_called()


@pytest.mark.parametrize("use_native", [False, True])
def test_webp_decode_rejects_null_premultiplication_result(monkeypatch, tmp_path, use_native):
    class FailedConversionImage(QImage):
        def convertTo(self, *_):
            self.swap(QImage())

    image = FailedConversionImage(2, 2, QImage.Format.Format_ARGB32)
    reader = SimpleNamespace(read=lambda: image)
    monkeypatch.setattr(atlas_runtime, "_open_webp_path_reader", lambda *_: nullcontext((reader, 0)))
    monkeypatch.setattr(atlas_runtime, "_atlas_dimensions", lambda *_: (2, 2))
    monkeypatch.setattr(atlas_runtime, "_MIB", 1)
    native = SimpleNamespace(premultiply=lambda source: source.convertTo()) if use_native else None
    monkeypatch.setattr(atlas_runtime, "image_operations", native)

    with pytest.raises(ValueError, match="could not be premultiplied"):
        atlas_runtime._decode_webp_path_image(tmp_path / "atlas.webp", None, "atlas", (2, 2))
    assert image.isNull()


@pytest.mark.parametrize("row,column,use_view", [(0, 1, True), (1, 0, True), (1, 1, False)])
def test_strided_crop_requires_storage_for_every_advertised_scanline(monkeypatch, row, column, use_view):
    views = []

    class ObservedImage(QImage):
        def __init__(self, buffer, width, height, stride, pixel_format):
            views.append((len(buffer), height * stride))
            assert len(buffer) >= height * stride
            super().__init__(buffer, width, height, stride, pixel_format)

    source = QImage(12, 10, QImage.Format.Format_ARGB32_Premultiplied)
    source.fill(Qt.GlobalColor.blue)
    source.setPixelColor(6, 6, QColor(255, 0, 0, 128))
    atlas = SimpleNamespace(cell_width=6, cell_height=5)
    copy = Mock(wraps=atlas_runtime._cell)
    monkeypatch.setattr(atlas_runtime, "_cell", copy)
    monkeypatch.setattr(atlas_runtime, "QImage", ObservedImage)
    result = atlas_runtime._AtlasCache.scale_strip_cell(source, atlas, row, column, 4, 3)

    assert bool(views) == use_view
    assert copy.call_count == (0 if use_view else 1)
    assert result == source.copy(column * 6, row * 5, 6, 5).scaled(4, 3, Qt.IgnoreAspectRatio, Qt.SmoothTransformation)


@pytest.mark.parametrize("limit", ["count", "pixels"])
def test_standalone_atlas_cache_releases_evicted_and_cleared_images_after_unlocking(monkeypatch, limit):
    definition = SimpleNamespace(atlases=(), icon_frame=(0, 0))
    cache = atlas_runtime._AtlasCache(definition, "", inspected_atlases=({}, {}))
    destroyed = []

    class Image:
        def __init__(self, key):
            self.key = key

        def width(self):
            return 2

        def height(self):
            return 2

        def __del__(self):
            destroyed.append((self.key, cache._lock._is_owned()))

    monkeypatch.setattr(cache, "_read", Image)
    monkeypatch.setattr(atlas_runtime, "_ATLAS_CACHE_COUNT", 1 if limit == "count" else 2)
    monkeypatch.setattr(atlas_runtime, "_ATLAS_CACHE_PIXELS", 8 if limit == "count" else 4)
    cache.preload("first")
    cache.preload("second")
    assert destroyed == [("first", False)]
    cache.clear()
    assert destroyed == [("first", False), ("second", False)]

"""Exercise caches, decode workers and file barriers across pet instances."""

from concurrent.futures import ThreadPoolExecutor
from contextvars import copy_context
from dataclasses import replace
from gc import collect
from os import utime
from pathlib import Path
import stat
from threading import Event, Thread
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QObject, QPoint, QPointF, QRect
from PySide6.QtGui import QColor, QImage

from shiyi_desktop_pet.animation_catalog import AnimationCatalog, AtlasFrameError
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet._animation_atlas import _inspect_atlases
from shiyi_desktop_pet.async_preloader import AsyncAtlasPreloader, DecodeBudgetBusy, PreloadCancelled
from shiyi_desktop_pet.models import RenderedFrame, VideoAtlasDefinition
from shiyi_desktop_pet.pet_registry import PetRegistry, PetRegistrySnapshot
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.render_resources import PackRevision, ScopedSurfaceCache, SharedRenderResources
from shiyi_desktop_pet.ui.previews import PreparedPreview, prepare_preview

from pack_support import dynamic_manifest, write_manifest
from test_multi_pet_routing import two_pets


def _image(color: str, width: int = 4, height: int = 2) -> QImage:
    image = QImage(width, height, QImage.Format.Format_ARGB32_Premultiplied)
    image.fill(QColor(color))
    return image


def _frame(identity, color="red") -> RenderedFrame:
    image = _image(color)
    return RenderedFrame(image, image, QRect(0, 0, 4, 2), QPoint(), identity)


@pytest.mark.parametrize("promote", ["urgent", "pinned", "ordinary", "aged", "decoded"])
def test_idle_prefetch_leaves_room_for_immediate_requests(tmp_path, monkeypatch, qtbot, promote):
    from shiyi_desktop_pet import async_preloader

    # Freeze the age policy so the test depends on event ordering only.
    monkeypatch.setattr(async_preloader, "_IDLE_PREFETCH_GRACE_SECONDS", 60)
    resources = SharedRenderResources(decode_budget_bytes=128, strip_workers=4)
    session = resources.open_session("pet", PackRevision(tmp_path / "pet.json", "uhd", "overlay", 1))
    preloader = AsyncAtlasPreloader(decode_session=session)
    started = [Event() for _ in range(4)]
    finish_read, finish_scale = Event(), Event()
    calls = []

    def request(i, **options):
        def work(current, publish, decoded):
            calls.append(i)
            started[i].set()
            if i < 2:
                assert finish_read.wait(5)
            decoded()
            assert finish_scale.wait(5)

        return preloader.request_strip_batch(
            i, work, 100, 1.0, decode_bytes=32, decoded_callback=True, **options,
        )

    try:
        for i in range(3):
            assert request(i, idle_prefetch=True)
        assert started[0].wait(2) and started[1].wait(2)
        with preloader._condition:
            assert preloader._shared_strip_submission is None
            assert tuple(preloader._strip_queue) == (2,)
        assert request(3) and started[3].wait(2)  # Unrelated requests can pass the waiting row.
        if promote == "decoded":
            finish_read.set()  # No need to wait for scaling.
        elif promote == "aged":
            with preloader._condition:
                preloader._strip_queue[2].queued_at -= 61
                preloader._wake_strip_workers()
        else:
            assert request(2, idle_prefetch=promote != "ordinary", urgent=promote == "urgent",
                           pinned=promote == "pinned")
        assert started[2].wait(2)
        assert sorted(calls) == list(range(4))
        finish_read.set()
        finish_scale.set()
        qtbot.waitUntil(lambda: resources.metrics()["active_strip_rows"] == 0)
        assert resources.metrics()["decode_bytes"] == 0
    finally:
        finish_read.set()
        finish_scale.set()
        preloader.shutdown()
        resources.shutdown()
        assert resources.wait_for_workers()


def test_begin_shutdown_preserves_active_read_and_releases_its_strip_budget(tmp_path):
    resources = SharedRenderResources(decode_budget_bytes=128, strip_workers=1)
    revision = PackRevision(tmp_path / "pet.json", "uhd", "overlay", 1)
    session = resources.open_session("pet", revision)
    started, resume, queued = Event(), Event(), Event()

    def hold_read():
        with session.processing():
            started.set()
            resume.wait(5)

    try:
        resources.schedule_strip(object(), hold_read, priority=0, amount=128)
        assert started.wait(2)
        resources.schedule_strip(object(), queued.set, priority=0, amount=64)
        assert resources.metrics()["queued_strip_rows"] == 1

        resources.begin_shutdown()
        assert not resources.wait_for_workers(deadline=0)
        assert resources.metrics()["queued_strip_rows"] == 0
        assert resources.metrics()["decode_bytes"] == 128
        for strip in (False, True):
            with pytest.raises(PreloadCancelled):
                resources.schedule(object(), queued.set, strip=strip, priority=0)
        barrier = resources.invalidate_revision(revision)
        assert barrier is not None and not barrier.is_set()
        resources.shutdown()
        assert not barrier.is_set()
        resume.set()
        assert barrier.wait(2)
        assert resources.wait_for_workers()
        assert not queued.is_set()
        assert resources.metrics()["active_strip_rows"] == resources.metrics()["decode_bytes"] == 0
    finally:
        resume.set()
        resources.shutdown()
        resources.wait_for_workers()


def _fail_start(monkeypatch, name, *, attempt=1):
    original = Thread.start
    count = 0

    def start(thread):
        nonlocal count
        if thread.name == name:
            count += 1
            if count == attempt:
                raise RuntimeError("injected thread start failure")
        return original(thread)

    monkeypatch.setattr(Thread, "start", start)


@pytest.mark.parametrize("strip", [False, True])
def test_v13_first_shared_worker_start_failure_rolls_back_and_recovers(tmp_path, monkeypatch, strip):
    resources = SharedRenderResources(decode_budget_bytes=128)
    owner, ran, failed = object(), Event(), Event()
    _fail_start(monkeypatch, "DesktopCompanionSharedStrip" if strip else "DesktopCompanionSharedAtlas")

    def schedule(callback):
        if strip:
            resources.schedule_strip(owner, callback, priority=0, amount=128)
        else:
            resources.schedule(owner, callback, strip=False, priority=0)

    try:
        with pytest.raises(RuntimeError, match="injected"):
            schedule(failed.set)
        assert not resources._ordinary._queued and not resources._strips._queued
        assert not resources._ordinary._workers and not resources._strips._workers
        assert resources.metrics()["decode_bytes"] == resources.metrics()["active_strip_rows"] == 0
        schedule(ran.set)
        assert ran.wait(2) and not failed.is_set()
    finally:
        resources.shutdown()
        assert resources.wait_for_workers()
    assert resources.metrics()["decode_bytes"] == 0


def test_v14_claimed_opening_row_finishes_when_next_worker_start_fails(tmp_path, qtbot, monkeypatch):
    resources = SharedRenderResources(decode_budget_bytes=128, strip_workers=2)
    session = resources.open_session("pet", PackRevision(tmp_path / "pet.json", "standard", "overlay", 1))
    preloader = AsyncAtlasPreloader(decode_session=session)
    _fail_start(monkeypatch, "DesktopCompanionSharedStrip", attempt=2)
    ran = []

    def decode(identity):
        def run(current, publish, decoded):
            ran.append(identity)
            frame = _frame(identity)
            publish(identity, frame, frame.image)
        return run

    try:
        batches = [(i, decode(i), {"frame_identities": (i,), "decode_bytes": 64, "surface_bytes": 32}) for i in range(2)]
        with qtbot.waitSignal(preloader.preloadFinished, timeout=1000) as result:
            preloader.request_opening_strip_batches(batches, "opening", 100, 1.0)
        assert result.args[1] == "opening" and isinstance(result.args[2], RuntimeError)
        qtbot.waitUntil(lambda: resources.metrics()["active_strip_rows"] == 0)
        assert preloader.detach() is None
        assert not preloader._active_strips and not preloader._strip_queue
        assert preloader._shared_strip_submission is None
        assert resources.metrics()["decode_bytes"] == 0
        assert resources.metrics()["planned_surface_bytes"] == 0
        with qtbot.waitSignal(preloader.preloadFinished, timeout=2000) as result:
            preloader.request_opening_strip_batches(batches, "retry", 100, 1.0)
        assert result.args[1:] == ["retry", None] and ran
    finally:
        preloader.shutdown()
        resources.shutdown()
        assert resources.wait_for_workers()


@pytest.mark.parametrize("held_by_strip", [False, True])
def test_v14_delayed_admission_start_failure_does_not_leak_revision_reads(
    tmp_path, qtbot, monkeypatch, held_by_strip,
):
    resources = SharedRenderResources(decode_budget_bytes=64, strip_workers=2)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    session = resources.open_session("pet", revision)
    preloader = AsyncAtlasPreloader(decode_session=session)
    entered, leave, drain = Event(), Event(), Event()
    _fail_start(monkeypatch, "DesktopCompanionSharedStrip", attempt=2 if held_by_strip else 1)

    def read():
        entered.set()
        assert leave.wait(3)
        return _image("red")

    def hold_budget():
        with session.processing():
            resources.read_image(revision, "source", 64, read, keep_for_composition=True, cache_raw=False)
        drain.set()

    if held_by_strip:
        resources.schedule_strip(object(), hold_budget, priority=0, amount=64)
    else:
        resources.schedule(object(), hold_budget, strip=False, priority=0)
    try:
        assert entered.wait(2)
        decode = lambda *_: pytest.fail("The failed strip must not run")
        batches = [("row", decode, {"frame_identities": ("one",), "decode_bytes": 64, "surface_bytes": 32})]
        with qtbot.waitSignal(preloader.preloadFinished, timeout=1000) as result:
            preloader.request_opening_strip_batches(batches, "delayed", 100, 1.0)
            assert resources.metrics()["queued_strip_rows"] == 1
            leave.set()
        assert result.args[1] == "delayed" and isinstance(result.args[2], RuntimeError)
        assert drain.wait(2)
        assert session.detach() is None
        assert preloader.detach() is None
        assert preloader._shared_strip_submission is None and not preloader._strip_queue
        metrics = resources.metrics()
        assert metrics["decode_bytes"] == metrics["active_strip_rows"] == metrics["queued_strip_rows"] == 0
        assert metrics["inflight_reads"] == 0
    finally:
        leave.set()
        preloader.shutdown()
        resources.shutdown()
        assert resources.wait_for_workers()


def test_v13_startup_media_schedule_failure_leaves_no_loop_or_stale_load(qtbot, monkeypatch):
    resources = SharedRenderResources()
    host = SimpleNamespace(_host_root=QObject(), _startup_loops=set(), _shut_down=False, render_resources=resources)
    _fail_start(monkeypatch, "DesktopCompanionSharedAtlas")
    loads = []
    try:
        with pytest.raises(RuntimeError, match="injected"):
            DesktopPetApplication._startup_media(host, lambda: loads.append("obsolete"))
        assert not host._startup_loops and not resources._ordinary._queued
        assert DesktopPetApplication._startup_media(host, lambda: "replacement") == "replacement"
        assert not loads and not host._startup_loops
    finally:
        resources.shutdown()
        assert resources.wait_for_workers()


def test_v13_preview_schedule_failure_releases_future_for_next_warmup_tick(qtbot, monkeypatch):
    resources = SharedRenderResources()
    icon = _image("red")
    pending = SimpleNamespace(load_icon=lambda: icon, source=SimpleNamespace(pet_id="preview"), fingerprint=None)
    previews = SimpleNamespace(next_pending=Mock(side_effect=[pending, pending, None]), finish_pending=Mock())
    host = SimpleNamespace(
        _shut_down=False, _preview_job=None, _pet_snapshot=SimpleNamespace(previews=previews),
        render_resources=resources, _preview_blocked=lambda _: False, logger=Mock(),
        _preview_warmup=Mock(), ui=Mock(),
    )
    _fail_start(monkeypatch, "DesktopCompanionSharedAtlas")
    try:
        DesktopPetApplication._warm_next_preview(host)
        assert host._preview_job is None
        DesktopPetApplication._warm_next_preview(host)
        qtbot.waitUntil(lambda: host._preview_job[2].done())
        DesktopPetApplication._warm_next_preview(host)
        previews.finish_pending.assert_called_once_with(
            pending, PreparedPreview(pending, prepare_preview("preview", icon), b""),
        )
        host.ui.notify_preview_ready.assert_called_once_with("preview")
        host.ui.refresh.assert_not_called()
    finally:
        resources.shutdown()
        assert resources.wait_for_workers()


def test_v14_start_failure_restores_replaced_same_owner_submission(monkeypatch):
    resources = SharedRenderResources(decode_budget_bytes=128, strip_workers=2)
    _fail_start(monkeypatch, "DesktopCompanionSharedStrip", attempt=2)
    owner, held, release, ran, obsolete = object(), Event(), Event(), Event(), Event()

    def hold():
        held.set()
        assert release.wait(3)

    try:
        resources.schedule_strip(object(), hold, priority=0, amount=64)
        assert held.wait(2)
        resources.schedule_strip(owner, ran.set, priority=1, amount=128)
        with pytest.raises(RuntimeError, match="injected"):
            resources.schedule_strip(owner, obsolete.set, priority=0, amount=32)
        assert resources.metrics()["queued_strip_rows"] == resources.metrics()["active_strip_rows"] == 1
        assert resources.metrics()["decode_bytes"] == 64
        assert not ran.is_set() and not obsolete.is_set()
        release.set()
        assert ran.wait(2) and not obsolete.is_set()
    finally:
        release.set()
        resources.shutdown()
        assert resources.wait_for_workers()
    metrics = resources.metrics()
    assert metrics["decode_bytes"] == metrics["active_strip_rows"] == metrics["queued_strip_rows"] == 0


@pytest.mark.parametrize("shared", [False, True])
@pytest.mark.parametrize("strip", [False, True])
def test_v13_opening_failure_notifies_and_same_frame_can_retry(tmp_path, qtbot, monkeypatch, shared, strip):
    resources = SharedRenderResources()
    session = resources.open_session("pet", PackRevision(tmp_path / "pet.json", "standard", "overlay", 1))
    preloader = AsyncAtlasPreloader(decode_session=session if shared else None)
    name = ("DesktopCompanionSharedStrip" if strip else "DesktopCompanionSharedAtlas") if shared else (
        "DesktopCompanionStripDecoder-0" if strip else "DesktopCompanionAtlasPreloader"
    )
    _fail_start(monkeypatch, name)
    frame = _frame("one")

    def request(payload):
        if strip:
            def decode(current, publish, decoded):
                assert current()
                publish("one", frame, frame.image)

            options = {"frame_identities": ("one",), "decode_bytes": 64, "surface_bytes": 32}
            preloader.request_opening_strip_batches([("row", decode, options)], payload, 100, 1.0)
        else:
            preloader.request(lambda: None, payload, prescale=("one", lambda: (frame, frame.image), 100, 1.0))

    try:
        with qtbot.waitSignal(preloader.preloadFinished, timeout=2000) as failed:
            request("first")
        assert failed.args[1] == "first" and isinstance(failed.args[2], RuntimeError)
        assert preloader.detach() is None and preloader._shared_strip_submission is None
        with qtbot.waitSignal(preloader.preloadFinished, timeout=2000) as retried:
            request("retry")
        assert retried.args[1:] == ["retry", None]
    finally:
        preloader.shutdown()
        resources.shutdown()
        assert resources.wait_for_workers()


def _write_atlas(path: Path, color: str, height: int) -> None:
    image = _image(color, 16, height)
    for y in range(height):
        for column in range(1, 16, 2):
            image.setPixelColor(column, y, QColor(0, 0, 0, 0))
    for column in range(2, 16, 2):
        image.setPixelColor(column, height - 1, QColor(column * 9, 100, 255 - column * 8))
    assert image.save(str(path), "WEBP", 100)


def _definition(root: Path, color: str):
    manifest = dynamic_manifest("sharedPet")
    manifest["atlases"]["character"].update(cellWidth=2, cellHeight=2)
    directory = write_manifest(root, manifest)
    path = directory / "spritesheet.webp"
    _write_atlas(path, color, 8)
    strips = tuple(directory / f"row-{row}.webp" for row in range(4))
    for strip in strips:
        _write_atlas(strip, color, 2)
    definition = PetRegistry._load_definition(directory, is_bundled=False)
    atlas = replace(definition.atlases[0], row_strips=strips)
    return replace(definition, atlases=(atlas,))


def test_revision_equality_keeps_source_and_directories_even_with_same_fingerprint(tmp_path):
    revision = PackRevision(tmp_path / "pet.json", "uhd", "same", 1, (tmp_path,), "pet")
    elsewhere = replace(revision, source=tmp_path / "other.json")
    addon = replace(revision, asset_directories=(tmp_path, tmp_path / "addon"))
    entries = {revision: "base", elsewhere: "other", addon: "addon"}
    assert len(entries) == 3
    assert entries[replace(revision, file_stamps=((revision.source,),))] == "base"
    assert entries[replace(addon)] == "addon"


def test_revision_resolves_each_asset_root_once_and_tracks_individual_files(tmp_path, monkeypatch):
    definition = _definition(tmp_path, "red")
    atlas = definition.atlases[0]
    addon = tmp_path / "addon"
    addon.mkdir()
    movie, mask = addon / "clip.mp4", addon / "mask.bin"
    movie.write_bytes(b"movie")
    mask.write_bytes(b"mask")
    video = VideoAtlasDefinition(movie, "av1", hitmask_path=mask)
    atlas = replace(atlas, path=atlas.row_strips[0], video=video)
    definition = replace(definition, atlases=(atlas,))
    paths = {path.resolve() for path in (definition.manifest_path, *atlas.row_strips, movie, mask)}
    expected = []
    for path in sorted(paths):
        info = path.stat()
        expected.append((path, info.st_size, info.st_mtime_ns, info.st_ctime_ns))
    resolutions = []
    resolve = Path.resolve

    def observe(path, *args, **kwargs):
        resolutions.append(path)
        return resolve(path, *args, **kwargs)

    monkeypatch.setattr(Path, "resolve", observe)
    revision = PackRevision.from_definition(definition)
    assert revision.file_stamps == tuple(expected)
    assert revision.asset_directories == tuple(sorted({path.parent for path in paths}))
    assert sorted(resolutions) == sorted((definition.manifest_path, atlas.path.parent, addon))
    assert revision.sources_match()
    mask.write_bytes(b"replacement")
    assert not revision.sources_match()
    assert PackRevision.from_definition(definition) != revision


def test_revision_tracks_missing_assets(tmp_path):
    definition = _definition(tmp_path, "red")
    atlas = definition.atlases[0]
    missing = atlas.path.with_name("missing.webp")
    definition = replace(definition, atlases=(replace(atlas, path=missing),))
    revision = PackRevision.from_definition(definition)
    assert (missing.resolve(),) in revision.file_stamps
    assert revision.sources_match()
    _write_atlas(missing, "lime", 2)
    assert not revision.sources_match()


def test_revision_follows_a_link_for_unvalidated_definitions(tmp_path):
    definition = _definition(tmp_path, "red")
    atlas = definition.atlases[0]
    link = tmp_path / "alias.webp"
    try:
        link.symlink_to(atlas.path)
    except OSError:
        pytest.skip("Creating a symbolic link is unavailable")
    revision = PackRevision.from_definition(replace(definition, atlases=(replace(atlas, path=link),)))
    assert {stamp[0] for stamp in revision.file_stamps} == {
        definition.manifest_path.resolve(), atlas.path.resolve(), *(path.resolve() for path in atlas.row_strips)
    }
    assert revision.asset_directories == (atlas.path.parent.resolve(),)


@pytest.mark.parametrize(("mode", "attributes"), [
    (stat.S_IFREG, stat.FILE_ATTRIBUTE_REPARSE_POINT),
    (stat.S_IFLNK, 0),
])
def test_revision_resolves_link_metadata_without_following_it_for_the_initial_stat(
    tmp_path, monkeypatch, mode, attributes,
):
    definition = _definition(tmp_path, "red")
    atlas = definition.atlases[0]
    alias = tmp_path / "alias.webp"
    original_stat, original_resolve = Path.stat, Path.resolve

    def inspect(path, *, follow_symlinks=True):
        if path == alias and not follow_symlinks:
            return SimpleNamespace(st_mode=mode, st_file_attributes=attributes)
        return original_stat(path, follow_symlinks=follow_symlinks)

    def resolve(path, *args, **kwargs):
        return original_resolve(atlas.path if path == alias else path, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", inspect)
    monkeypatch.setattr(Path, "resolve", resolve)
    revision = PackRevision.from_definition(replace(definition, atlases=(replace(atlas, path=alias),)))
    assert revision.file_stamps == PackRevision.from_definition(definition).file_stamps
    assert revision.sources_match()


def test_revision_isolates_source_tier_overlay_and_reloads(tmp_path):
    shared = SharedRenderResources()
    first_definition = _definition(tmp_path / "one", "red")
    catalog = AnimationCatalog(first_definition, render_resources=shared)
    try:
        first = catalog.pack_revision
        second = AnimationCatalog(first_definition, render_resources=shared)
        assert first == second.pack_revision
        assert first.pet_id == "sharedPet"
        assert first.source_root == first_definition.manifest_path.parent.resolve()
        red = shared.open_session("a", first).surface_cache
        other_path = AnimationCatalog(_definition(tmp_path / "two", "blue"), render_resources=shared)
        tier = AnimationCatalog(replace(first_definition, pack_tier="hd"), render_resources=shared)
        addon = AnimationCatalog(
            replace(first_definition, installed_addons=("newLayer",)), render_resources=shared,
        )
        assert len({first, other_path.pack_revision, tier.pack_revision, addon.pack_revision}) == 4
        with pytest.raises(PreloadCancelled, match="Pack revision retired"):
            shared.open_session("late", first)
        identity = catalog.frame_request_key("hello", 0)
        assert identity == other_path.frame_request_key("hello", 0)
        blue = shared.open_session("b", other_path.pack_revision).surface_cache
        red.put(identity, 100, 1.0, _image("red"))
        assert blue.get(identity, 100, 1.0) is None
        assert shared.invalidate_revision(first) is None
        strip = first_definition.atlases[0].row_strips[2]
        _write_atlas(strip, "lime", 2)
        reload = shared.bind_catalog(second, reload=True)
        assert reload.reload_epoch > first.reload_epoch
        assert reload.overlay_fingerprint != first.overlay_fingerprint
        assert second.frame_request_key("hello", 0) == identity
        assert second.rendered_frame("hello", 0).image.pixelColor(0, 0).green() > 100
        assert red.get(identity, 100, 1.0) is None
    finally:
        shared.shutdown()


def test_publication_retires_displaced_fingerprints_after_last_reader_and_keeps_scanned_variants(tmp_path):
    definition = _definition(tmp_path, "red")
    shared = SharedRenderResources()
    first = AnimationCatalog(definition, render_resources=shared).pack_revision
    session = shared.open_session("already-open", first)
    other = AnimationCatalog(replace(definition, pet_id="anotherPet"), render_resources=shared).pack_revision
    previous = []
    try:
        for index in range(32):
            with shared.reloading(definition.pet_id) as publish:
                candidate = replace(definition, display_name=str(index))
                base = AnimationCatalog(candidate, render_resources=shared).pack_revision
                overlay = AnimationCatalog(replace(candidate, installed_addons=("effect",)),
                                           render_resources=shared).pack_revision
                publish()
            for obsolete in (first, *previous):
                with pytest.raises(PreloadCancelled):
                    shared.open_session("late", obsolete)
            assert all(shared.is_valid(revision) for revision in (first, other, base, overlay))
            assert shared.metrics()["live_revisions"] == 4
            previous = [base, overlay]
        with session.processing():
            session.detach()
            assert shared.is_valid(first)
        assert not shared.is_valid(first)
        assert shared.metrics()["live_revisions"] == 3
    finally:
        session.detach()
        shared.shutdown()


def test_ordinary_reinspection_retires_unleased_fingerprints(tmp_path):
    definition = _definition(tmp_path, "red")
    registry = PetRegistry(tmp_path, None)
    resources = registry.render_resources = SharedRenderResources()
    inspection = _inspect_atlases(definition, definition.atlases[0].key)
    snapshot = PetRegistrySnapshot((definition,), (), _inspections={definition.manifest_path: inspection})
    atlas = definition.atlases[0].row_strips[0]
    original_stamp = atlas.stat()
    revisions = []
    try:
        for index in range(32):
            _write_atlas(atlas, "red" if index % 2 else "blue", 2)
            utime(atlas, ns=(original_stamp.st_atime_ns, original_stamp.st_mtime_ns + (index + 1) * 10**9))
            current = registry.load_inspected_catalog(snapshot, definition).pack_revision
            resources.open_session("switching", current).detach()
            revisions.append(current)
            if index == 0:
                sibling = resources.open_session("sibling", current)

        assert len({revision.overlay_fingerprint for revision in revisions}) == 32
        assert resources.metrics()["live_revisions"] == 2
        with sibling.processing():
            sibling.detach()
            assert resources.is_valid(revisions[0])
            with pytest.raises(PreloadCancelled, match="Pack revision retired"):
                resources.open_session("late", revisions[0])
        assert resources.metrics()["live_revisions"] == 1
        for obsolete in revisions[:-1]:
            with pytest.raises(PreloadCancelled, match="Pack revision retired"):
                resources.open_session("late", obsolete)
        resources.open_session("current", current).detach()
    finally:
        resources.shutdown()


def test_binding_replaces_a_superseded_revision_even_while_its_session_is_live(tmp_path):
    resources = SharedRenderResources()
    catalog = AnimationCatalog(_definition(tmp_path, "red"), render_resources=resources)
    superseded = catalog.pack_revision
    sibling = resources.open_session("sibling", superseded)
    try:
        resources.invalidate_revision(superseded, only_if_unused=True)
        assert resources.is_valid(superseded)
        replacement = resources.bind_catalog(catalog)
        assert replacement.reload_epoch > superseded.reload_epoch
        resources.open_session("returning", replacement).detach()
        with sibling.processing():
            assert resources.is_valid(superseded)
        sibling.detach()
        assert not resources.is_valid(superseded)
        assert resources.bind_catalog(catalog) == replacement
    finally:
        resources.shutdown()


def test_complete_publication_retires_removed_and_deferred_pack_revisions_and_late_preview(tmp_path):
    definition = _definition(tmp_path / "base", "red")
    removed = replace(_definition(tmp_path / "removed", "blue"), pet_id="removed")
    registry = PetRegistry(tmp_path / "base", None)
    resources = registry.render_resources = SharedRenderResources()
    inspection = _inspect_atlases(definition, definition.atlases[0].key)
    try:
        old = AnimationCatalog(definition, inspected_atlases=inspection, render_resources=resources).pack_revision
        gone = AnimationCatalog(removed, render_resources=resources).pack_revision
        changed = replace(definition, display_name="Changed")
        latest = _inspect_atlases(changed, changed.atlases[0].key)
        snapshot = PetRegistrySnapshot((changed,), (), _inspections={changed.manifest_path: latest})
        with resources.reloading(None) as publish:
            publish(replace(snapshot, scan_complete=False))
        assert not resources.is_valid(old) and resources.is_valid(gone)
        with resources.reloading(None) as publish:
            current = registry.load_inspected_catalog(snapshot, changed).pack_revision
            rejected = AnimationCatalog(removed, render_resources=resources).pack_revision
            publish(snapshot)
        assert registry._load_preview_icon(definition, inspection) is not None
        assert resources.metrics()["live_revisions"] == 1 and resources.is_valid(current)
        for revision in (old, gone, rejected):
            with pytest.raises(PreloadCancelled):
                resources.open_session("late", revision)
    finally:
        resources.shutdown()


def test_worker_cannot_bind_in_abandoned_reload_context(tmp_path):
    resources = SharedRenderResources()
    catalog = AnimationCatalog(_definition(tmp_path, "red"))
    try:
        with resources.reloading(catalog.pet_id):
            worker_context = copy_context()
        with pytest.raises(PreloadCancelled):
            worker_context.run(resources.bind_catalog, catalog)
        assert not resources.metrics()["live_revisions"]
    finally:
        resources.shutdown()


def test_claims_scope_retarget_and_account_for_shared_bytes_once(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=512)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    first = shared.open_session("a", revision)
    second = shared.open_session("b", revision)
    a, b = first.surface_cache, second.surface_cache
    try:
        frame = _frame("cell")
        assert a.put("cell", 100, 1.0, frame.image, frame=frame, resident=True, priority=6, tag="left")
        assert b.get_ready(("cell", 100, 1000, False), resident=True, priority=2, tag="right")
        occupied = shared.surface_cache.bytes_used
        assert occupied == frame.image.sizeInBytes()
        assert a.demote_resident_except(tag_predicate=lambda tag: tag == "right") == 0
        assert shared.surface_cache.resident_bytes == occupied
        assert b.put("cell", 200, 2.0, frame.image, frame=frame, resident=True)
        assert b.put("cell", 200, 2.0, frame.image, frame=frame, resident=True, cap_to_native=True)
        assert b.demote_resident_except(scale_percent=200, cap_to_native=True) == 2
        assert shared.surface_cache.resident_bytes == occupied
        first.detach()
        assert shared.surface_cache.bytes_used == occupied * 3
        assert b.get("cell", 100, 1.0) is frame.image
        second.detach()
        assert shared.surface_cache.bytes_used == 0
    finally:
        shared.shutdown()


def test_quota_reclaims_borrowed_resident_and_stream_bytes(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=100, memory_bytes=8 * 1024**3)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    a = shared.open_session("a", revision).surface_cache
    b = shared.open_session("b", revision).surface_cache
    try:
        assert shared.resident_quota_for(2) == 32
        assert shared.stream_quota_for(2) == 17
        for key in ("a1", "a2"):
            frame = _frame(key)
            assert a.put(key, 100, 1.0, frame.image, frame=frame, resident=True, priority=10)
        urgent = _frame("b1")
        assert b.put("b1", 100, 1.0, urgent.image, frame=urgent, resident=True)
        assert shared.surface_cache.resident_bytes == 64
        assert b.put("ahead", 100, 1.0, _image("blue", 4, 1))
        assert a.get("a1", 100, 1.0) is None
        assert b.get("b1", 100, 1.0) is urgent.image
        assert shared.evaluate_spawn_capacity(2).reason == "soft_limit"
        assert shared.evaluate_spawn_capacity(3, allow_above_soft=True).accepted
        assert shared.evaluate_spawn_capacity(6, allow_above_soft=True).reason == "hard_limit"
        assert shared.evaluate_spawn_capacity(0, required_bytes=101).reason == "budget"
    finally:
        shared.shutdown()


def test_scoped_resident_claims_survive_oversized_stream_and_priority_borrowing(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=100)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    a = shared.open_session("a", revision).surface_cache
    b = shared.open_session("b", revision).surface_cache
    first, protected, ahead = _frame("a"), _frame("b"), _image("blue", 4, 1)
    try:
        assert a.put("a", 100, 1.0, first.image, frame=first, resident=True, priority=10)
        assert b.put("b", 100, 1.0, protected.image, frame=protected, resident=True)
        assert a.put("ahead", 100, 1.0, ahead)
        assert not a.put("oversized", 100, 1.0, _image("red", 12, 1))
        assert shared.surface_cache.bytes_used == 80
        assert a.get("ahead", 100, 1.0) is ahead
        assert a.put("borrow", 100, 1.0, first.image, frame=first, resident=True, priority=5)
        assert shared.surface_cache.resident_bytes == 64
        a.clear()
        assert shared.surface_cache.resident_bytes == protected.image.sizeInBytes()
        assert b.get_ready(("b", 100, 1000, False))[0] is protected
    finally:
        shared.shutdown()


def test_idle_trim_only_reclaims_private_unplanned_tails_one_cell_at_a_time(tmp_path, monkeypatch):
    shared = SharedRenderResources(surface_cache_bytes=320)
    revision = PackRevision(tmp_path / "pet.json", "uhd", "overlay", 1)
    a = shared.open_session("a", revision).surface_cache
    b = shared.open_session("b", revision).surface_cache
    queued = []

    def schedule(owner, work, *, strip, priority):
        assert not strip and priority > 2
        queued.append(work)

    monkeypatch.setattr(shared, "schedule", schedule)
    try:
        for key, index in (("open", 0), ("near", 9), ("end", 10), ("shared", 11),
                           ("planned", 12), ("resident", 13), ("other", 14), ("last", 15)):
            action = "idle" if key == "other" else "spell"
            frame = _frame(("pet", action, "full", index, ()))
            assert a.put(key, 100, 1, frame.image, frame=frame, resident=key == "resident")
        assert b.get("shared", 100, 1) is not None
        assert b.reserve_stream_plan("next", {"planned": 32}, 100, 1)
        assert shared.surface_cache.bytes_used == a.bytes_used == 256
        a.trim_spent_streams(frozenset({"spell"}))
        queued.pop()()
        assert a.get("end", 100, 1) is None
        assert shared.surface_cache.bytes_used == a.bytes_used == 224
        a.trim_spent_streams(frozenset())  # A replay preempts cleanup.
        queued.pop()()
        assert not queued and a.get("last", 100, 1) is not None
        a.trim_spent_streams(frozenset({"spell"}))
        queued.pop()()
        queued.pop()()
        assert not queued and a.get("last", 100, 1) is None
        assert shared.surface_cache.bytes_used == a.bytes_used == 192
        assert shared.surface_cache.resident_bytes == shared.surface_cache.planned_stream_bytes == 32
        assert b.bytes_used == 32
        for key in ("open", "near", "shared", "planned", "resident", "other"):
            assert a.get(key, 100, 1) is not None
        b.release_stream_plan("next")
        a.trim_spent_streams(frozenset({"spell"}))
        a.clear()
        frame = _frame(("pet", "spell", "full", 20, ()))
        assert a.put("new", 100, 1, frame.image, frame=frame)
        queued.pop()()
        assert not queued and a.get("new", 100, 1) is frame.image
        assert shared.surface_cache.bytes_used == 64
    finally:
        shared.shutdown()


def test_live_trim_keeps_previous_fallbacks_and_respects_new_pins(tmp_path, monkeypatch):
    shared = SharedRenderResources(surface_cache_bytes=320)
    revision = PackRevision(tmp_path / "pet.json", "uhd", "overlay", 1)
    a = shared.open_session("a", revision).surface_cache
    b = shared.open_session("b", revision).surface_cache
    queued = []
    monkeypatch.setattr(shared, "schedule", lambda owner, work, **kwargs: queued.append(work))
    try:
        for i in range(9, 18):
            frame = _frame(("pet", "spell", "full", i, ()))
            assert a.put(i, 100, 1, frame.image, frame=frame)
        actions = frozenset({"spell"})
        a.trim_spent_streams(actions, before=14)
        queued.pop()()
        # Leave the oldest reusable cell for natural LRU eviction. Clearing
        # later cells first would strand a large prefix in the idle cache.
        assert not queued and shared.surface_cache.bytes_used == 9 * 32
        assert a.get(9, 100, 1) is not None  # Simulate recent use of the prefix.
        a.trim_spent_streams(actions, before=11)
        a.trim_spent_streams(actions, before=14)
        assert len(queued) == 1
        assert b.reserve_stream_plan("live", {11: 32}, 100, 1)
        assert b.get(12, 100, 1) is not None
        for _ in range(3):
            queued.pop()()
        assert not queued
        assert a.get(10, 100, 1) is None and a.get(13, 100, 1) is None
        for index in (9, 11, 12, 14, 15, 16, 17):
            assert a.get(index, 100, 1) is not None
        assert shared.surface_cache.bytes_used == 7 * 32
        a.trim_spent_streams(actions, before=17)
        a.trim_spent_streams(frozenset())
        queued.pop()()
        assert not queued and a.get(14, 100, 1) is not None
        b.release_stream_plan("live")
        a.trim_spent_streams(actions)
        for _ in range(6):
            queued.pop()()
        assert not queued
        assert a.get(9, 100, 1) is not None and b.get(12, 100, 1) is not None
        assert shared.surface_cache.bytes_used == 2 * 32
    finally:
        shared.shutdown()


def test_denied_scoped_replacement_preserves_ready_frame_and_mask(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=128)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    a = shared.open_session("a", revision).surface_cache
    b = shared.open_session("b", revision).surface_cache
    first, protected, mask = _frame("a"), _frame("b"), _image("white", 1, 1)
    try:
        assert a.put("a", 100, 1.0, first.image, frame=first, resident=True)
        assert b.put("b", 100, 1.0, protected.image, frame=protected, mask=mask, resident=True)
        oversized = _image("red", 22, 1)
        assert not a.put("b", 100, 1.0, oversized, frame=replace(protected, image=oversized, body_image=oversized))
        assert b.get_ready(("b", 100, 1000, False)) == (protected, protected.image, mask)
        assert shared.surface_cache.bytes_used == 68
        assert shared.surface_cache.resident_bytes == 68
        assert a.put("b", 100, 1.0, protected.image, frame=protected)
        assert b.get_ready(("b", 100, 1000, False))[2] is mask
    finally:
        shared.shutdown()


def test_scoped_preloader_retries_admission_after_resident_pressure(qtbot, tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=100)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    a = shared.open_session("a", revision)
    b = shared.open_session("b", revision)
    preloader = AsyncAtlasPreloader(decode_session=a)
    small = _frame("resident")
    larger = _image("red", 12, 1)
    waiting = RenderedFrame(larger, larger, larger.rect(), QPoint(), "waiting")
    calls = []

    def render():
        calls.append("waiting")
        return waiting, larger

    try:
        assert a.surface_cache.put("a", 100, 1.0, small.image, frame=small, resident=True)
        assert b.surface_cache.put("b", 100, 1.0, small.image, frame=small, resident=True)
        preloader.request_frame("waiting", render, 100, 1.0)
        qtbot.waitUntil(lambda: len(calls) == 1 and preloader._active is None)
        assert not preloader.is_frame_cached("waiting", 100, 1.0)
        b.detach()
        preloader.request_frame("waiting", render, 100, 1.0)
        qtbot.waitUntil(lambda: preloader.is_frame_cached("waiting", 100, 1.0))
        assert len(calls) == 2
        assert preloader.ready_frame("waiting", 100, 1.0)[1] is larger
    finally:
        preloader.shutdown()
        shared.shutdown()


def test_discarded_scoped_cache_releases_only_its_own_claims(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=128)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    discarded = ScopedSurfaceCache(shared, revision)
    retained = ScopedSurfaceCache(shared, revision)
    frame = _frame("shared")
    try:
        assert discarded.put("shared", 100, 1.0, frame.image, frame=frame, resident=True)
        assert retained.get_ready(("shared", 100, 1000, False), resident=True)[0] is frame
        assert discarded.put("private", 100, 1.0, _image("blue"))
        del discarded
        collect()
        assert shared.surface_cache.bytes_used == frame.image.sizeInBytes()
        assert retained.get_ready(("shared", 100, 1000, False))[0] is frame
        assert retained.get("private", 100, 1.0) is None
        retained.clear()
        assert not shared.surface_cache
    finally:
        shared.shutdown()


def test_same_revision_coalesces_raw_strip_reads_and_cancel_drains(qtbot, tmp_path, monkeypatch):
    definition = _definition(tmp_path, "red")
    row_bytes = 16 * 2 * 4 + definition.atlases[0].row_strips[2].stat().st_size
    shared = SharedRenderResources(strip_workers=2, decode_budget_bytes=row_bytes)
    catalog_a = AnimationCatalog(definition, render_resources=shared)
    catalog_b = AnimationCatalog(definition, render_resources=shared)
    session_a = shared.open_session("a", catalog_a.pack_revision)
    session_b = shared.open_session("b", catalog_b.pack_revision)
    preloader_a = AsyncAtlasPreloader(decode_session=session_a)
    preloader_b = AsyncAtlasPreloader(decode_session=session_b)
    entered, resume, follower, decoded = Event(), Event(), Event(), Event()
    reader = catalog_a._atlas_cache._read_strip
    reads = []

    def slow_read(key, row):
        reads.append((key, row))
        entered.set()
        assert resume.wait(3)
        return reader(key, row)

    monkeypatch.setattr(catalog_a._atlas_cache, "_read_strip", slow_read)
    monkeypatch.setattr(catalog_b._atlas_cache, "_read_strip", lambda *args: pytest.fail("second row read"))

    def follower_read():
        follower.set()
        catalog_b.preload_row("character", 2)
        decoded.set()

    try:
        preloader_a.request_lookahead("row-two", lambda: catalog_a.preload_row("character", 2))
        assert entered.wait(3)
        assert shared.metrics()["decode_bytes"] == row_bytes
        preloader_b.request_lookahead("row-two", follower_read)
        assert follower.wait(3)
        barrier = preloader_a.detach()
        session_a_drained = session_a.detach()
        assert barrier is not None and not barrier.is_set()
        assert session_a_drained is not None and not session_a_drained.is_set()
        assert catalog_a.pack_revision in shared.revisions_for_directory(definition.manifest_path.parent)
        resume.set()
        assert barrier.wait(3) and session_a_drained.wait(3) and decoded.wait(3)
        assert reads == [("character", 2)]
        assert catalog_b._atlas_cache.is_cell_resident("character", 2)
    finally:
        resume.set()
        preloader_a.shutdown()
        preloader_b.shutdown()
        shared.shutdown()


def test_invalidate_directory_includes_closed_session_ordinary_read(qtbot, tmp_path):
    shared = SharedRenderResources()
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    session = shared.open_session("a", revision)
    preloader = AsyncAtlasPreloader(decode_session=session)
    entered, resume = Event(), Event()

    def read():
        entered.set()
        assert resume.wait(3)

    try:
        preloader.request(read, "old-clip")
        assert entered.wait(3)
        assert session.detach() is not None
        events = shared.invalidate_directory(tmp_path)
        assert len(events) == 1 and not events[0].is_set()
        with pytest.raises(PreloadCancelled):
            shared.open_session("b", revision)
        resume.set()
        assert events[0].wait(3)
    finally:
        resume.set()
        preloader.shutdown()
        shared.shutdown()


def test_shared_opening_frame_survives_eviction(qtbot, tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=32)
    session = shared.open_session("a", PackRevision(tmp_path / "pet.json", "standard", "overlay", 1))
    preloader = AsyncAtlasPreloader(decode_session=session)
    first, later = _frame("first"), _frame("later", "blue")
    done = []
    preloader.preloadFinished.connect(lambda *args: done.append(args))

    def work(_, publish, on_decoded):
        on_decoded()
        assert publish("first", first, first.image)
        assert publish("later", later, later.image)

    try:
        generation = preloader.request_opening_strip_batch(
            "row", work, "opening", 100, 1.0, opening_identity="first", stagger_decode=True,
        )
        qtbot.waitUntil(lambda: bool(done))
        assert done == [(generation, "opening", None)]
        assert not session.surface_cache.contains_ready("first", 100, 1.0)
        assert preloader.ready_frame("first", 100, 1.0)[1] is first.image
    finally:
        preloader.shutdown()
        shared.shutdown()


def test_windows_share_asymmetric_canonical_pixels_and_build_the_mirrored_mask(qtbot, tmp_path, monkeypatch):
    definition = _definition(tmp_path, "red")
    shared = SharedRenderResources()
    catalog_a = AnimationCatalog(definition, render_resources=shared)
    catalog_b = AnimationCatalog(definition, render_resources=shared)
    session_a = shared.open_session("a", catalog_a.pack_revision)
    session_b = shared.open_session("b", catalog_b.pack_revision)
    unmasked = PetWindow(catalog_a, use_window_mask=False)
    masked = PetWindow(catalog_b, use_window_mask=True)
    qtbot.addWidget(unmasked)
    qtbot.addWidget(masked)
    unmasked.set_render_session(session_a)
    masked.set_render_session(session_b)
    monkeypatch.setattr(unmasked, "devicePixelRatioF", lambda: 1.0)
    monkeypatch.setattr(masked, "devicePixelRatioF", lambda: 1.0)

    try:
        identity, right_frame, surface = catalog_a.decode_strip_batch(
            "walkRight", "character", 1, 100, 1.0, use_canonical_mirror=True,
        )[0]
        assert identity == catalog_b.strip_surface_key("walkLeft", 0)
        assert surface.pixelColor(0, 0).alpha() == 255
        assert surface.pixelColor(1, 0).alpha() == 0
        assert session_a.surface_cache.put(identity, 100, 1.0, surface, frame=right_frame, resident=True)
        unmasked.set_frame(right_frame, 100, prescaled=surface, preserve_anchor=False)
        left_frame = catalog_b.make_strip_rendered_frame("walkLeft", 0, "full", surface)
        masked.set_frame(left_frame, 100, preserve_anchor=False)
        assert unmasked.mask().isEmpty()
        assert masked._scaled_image is surface
        assert masked.mask().contains(QPoint(1, 0))
        assert not masked.mask().contains(QPoint(0, 0))
        assert masked.body_hit_test(QPointF(1.5, 0.5))
        assert not masked.body_hit_test(QPointF(0.5, 0.5))

        monkeypatch.setattr(masked, "devicePixelRatioF", lambda: 2.0)
        masked.set_frame(left_frame, 100, preserve_anchor=False)
        assert masked._scaled_image.devicePixelRatio() == 2.0
        assert masked._scaled_image.width() == 2 * surface.width()
        assert unmasked._scaled_image is surface
        assert session_a.surface_cache.get(identity, 100, 1.0) is surface
    finally:
        unmasked.close()
        masked.close()
        shared.shutdown()


def test_shared_decode_budget_rejects_oversized_reader_without_opening_a_file(tmp_path, monkeypatch):
    catalog = AnimationCatalog(_definition(tmp_path, "red"))
    shared = SharedRenderResources(decode_budget_bytes=127)
    try:
        shared.bind_catalog(catalog)
        monkeypatch.setattr(catalog._atlas_cache, "_read_strip", lambda *args: pytest.fail("opened oversized strip"))
        with pytest.raises(AtlasFrameError, match="exceeds the shared decode budget"):
            catalog.rendered_frame("hello", 0)
    finally:
        shared.shutdown()


def test_same_strip_consumers_share_the_reservation_until_composition_finishes(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=64, decode_budget_bytes=128)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    first = shared.open_session("first", revision)
    follower = shared.open_session("follower", revision)
    other = shared.open_session("other", revision)
    holding, following, waiting, other_decoded, finish_first, finish_follower = (Event() for _ in range(6))

    def hold_strip():
        with first.processing():
            shared.read_image(revision, "strip", 96, lambda: _image("red", 12), keep_for_composition=True)
            holding.set()
            assert finish_first.wait(3)

    def follow_strip():
        with follower.processing():
            shared.read_image(
                revision, "strip", 96, lambda: pytest.fail("shared strip decoded twice"), keep_for_composition=True,
            )
            following.set()
            assert finish_follower.wait(3)

    def read_other():
        def decode():
            other_decoded.set()
            return _image("blue", 8)

        with other.processing():
            waiting.set()
            shared.read_image(revision, "other", 64, decode)

    try:
        with ThreadPoolExecutor(3) as workers:
            try:
                producer = workers.submit(hold_strip)
                assert holding.wait(3)
                subscriber = workers.submit(follow_strip)
                assert following.wait(3)
                pending = workers.submit(read_other)
                assert waiting.wait(3)
                assert not other_decoded.wait(0.05)
                finish_first.set()
                producer.result(3)
                assert not other_decoded.wait(0.05)
                finish_follower.set()
                subscriber.result(3)
                pending.result(3)
                assert other_decoded.is_set()
            finally:
                finish_first.set()
                finish_follower.set()
    finally:
        shared.shutdown()


def test_shared_catalogs_reuse_native_frames_and_do_not_retain_whole_actions(tmp_path, monkeypatch):
    shared = SharedRenderResources(surface_cache_bytes=1024)
    definition = _definition(tmp_path, "red")
    first = AnimationCatalog(definition, render_resources=shared)
    second = AnimationCatalog(definition, render_resources=shared)
    composed = []
    original = second._compose_frame

    def compose(action, index, quality):
        composed.append(index)
        return original(action, index, quality)

    monkeypatch.setattr(second, "_compose_frame", compose)
    try:
        raw_bytes = shared.surface_cache.bytes_used
        first_frame = first.rendered_frame("rest", 0)
        frame_bytes = first_frame.image.sizeInBytes()
        assert not first._rendered_frame_cache
        assert shared.surface_cache.bytes_used == raw_bytes + frame_bytes
        assert second.rendered_frame("rest", 0) is first_frame
        assert not composed
        assert shared.surface_cache.bytes_used == raw_bytes + frame_bytes
        first.clear_frame_cache()
        assert second.rendered_frame("rest", 0) is first_frame
        frames = second.rendered_frames("rest")
        assert frames[0] is first_frame and len(frames) == 3
        assert composed == [1, 2]
        assert not second._rendered_actions and not second._rendered_frame_cache
        assert shared.surface_cache.bytes_used == raw_bytes + frame_bytes
        second.clear_frame_cache()
        assert shared.surface_cache.bytes_used == raw_bytes
        idle, body = first._transition_scaled_idle("default", "full", 4, 4, 4, 4)
        shared_idle, shared_body = second._transition_scaled_idle("default", "full", 4, 4, 4, 4)
        assert idle is shared_idle and body is shared_body
        assert not first._transition_idle_cache and not second._transition_idle_cache
        assert shared.surface_cache.bytes_used == raw_bytes + idle.sizeInBytes()
    finally:
        shared.shutdown()


def test_decode_budget_contention_distinguishes_impossible_compositions(tmp_path):
    shared = SharedRenderResources(surface_cache_bytes=64, decode_budget_bytes=128)
    revision = PackRevision(tmp_path / "pet.json", "standard", "overlay", 1)
    first = shared.open_session("a", revision)
    second = shared.open_session("b", revision)
    held, release = Event(), Event()

    def hold():
        with second.processing():
            shared.read_image(revision, "other", 64, lambda: _image("blue", 8), keep_for_composition=True)
            held.set()
            assert release.wait(3)

    def unexpected_read():
        pytest.fail("opened a file without decode budget")

    try:
        with ThreadPoolExecutor(1) as workers:
            future = workers.submit(hold)
            try:
                assert held.wait(3)
                with first.processing():
                    shared.read_image(revision, "first", 64, lambda: _image("red", 8), keep_for_composition=True)
                    with pytest.raises(DecodeBudgetBusy):
                        shared.read_image(revision, "retry", 32, unexpected_read)
                    with pytest.raises(ValueError, match="composition exceeds"):
                        shared.read_image(revision, "impossible", 65, unexpected_read)
                    release.set()
                    future.result(3)
                    retry = shared.read_image(revision, "retry", 32, lambda: _image("red"))
                    assert not retry.isNull()
            finally:
                release.set()
    finally:
        shared.shutdown()


def test_two_windows_reuse_then_reload_the_same_pack_epoch(two_pets):
    app, first, second, *_ = two_pets
    shared = app.render_resources
    old = first.pack_revision
    assert old == second.pack_revision
    assert first.window._surface_cache is first._preloader.surface_cache
    assert second.window._surface_cache is second._preloader.surface_cache
    assert shared.visible_count == 2
    assert first._resident_budget_bytes() == shared.resident_quota_for(2)
    frame = _frame(("cell", "sentinel"), "blue")
    source = first.window._surface_cache
    source.put(frame.identity, 100, 1.0, frame.image, frame=frame, resident=True)
    assert second._ready_surface(frame.identity, 100, 1.0, False, resident=True)[1] is frame.image

    assert app._refresh_pets(notify=False)
    assert first.pack_revision == second.pack_revision
    assert first.pack_revision.reload_epoch > old.reload_epoch
    assert second._ready_surface(frame.identity, 100, 1.0, False) is None
    second.window._surface_cache.put(frame.identity, 100, 2.0, frame.image, frame=frame, resident=True)
    app._close_pet_instance(first.instance_id)
    assert shared.visible_count == 1 and second._resident_budget_bytes() == shared.resident_quota_for(1)
    assert second._ready_surface(frame.identity, 100, 2.0, False)[1] is frame.image


def test_forced_reload_and_pack_replacement_with_a_live_sibling(two_pets):
    app, first, second, *_ = two_pets
    previous = second.pack_revision
    first._switch_pet(first.pet_id, force=True)
    assert first.pack_revision.reload_epoch > previous.reload_epoch
    assert second.pack_revision == previous
    assert app.render_resources.is_valid(previous)

    before = first.pack_revision
    with pytest.raises(OSError, match="simulated rollback"):
        with app._voice_files.changing(first.catalog.manifest_path.parent, None):
            with pytest.raises(ValueError):
                app.add_instance_for_testing("third", first.pet_id)
            first._switch_pet(first.pet_id, force=True)
            assert first.pack_revision == before
            assert not app._refresh_pets(notify=False, changed_pet=first.pet_id)
            raise OSError("simulated rollback")

    assert first.pack_revision == second.pack_revision
    assert first.pack_revision.reload_epoch > before.reload_epoch
    assert app.render_resources.is_valid(first.pack_revision)

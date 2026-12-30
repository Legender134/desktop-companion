from __future__ import annotations

import ctypes
from dataclasses import replace
import json
import os
from pathlib import Path
import shutil
import stat
import subprocess
import sys
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock

from jsonschema import Draft202012Validator
import pytest
from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QLabel, QPushButton

from app_support import _StaticPetRegistry, _controller
from pack_support import dynamic_atlas, dynamic_manifest, write_manifest
from shiyi_desktop_pet import _pet_manifest, _pet_pack_files, _video_playback
from shiyi_desktop_pet._animation_atlas import AtlasFrameError
from shiyi_desktop_pet._mf_video_decoder import CompactHitmask, HardwareVideoFallbackError, MFVideoAtlasReader
from shiyi_desktop_pet.addon_pack import apply_addon_pack
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.hardware_capabilities import DEFAULT_VIDEO_BREAKER, probe_hardware_capabilities
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import PetSequenceDefinition, PetSequenceStep, VideoAtlasDefinition
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.resource_monitor import ProcessResourceSampler
from shiyi_desktop_pet.settings import AppSettings, SettingsStore


_VIDEO = {"path": "motion.mp4", "codec": "hevc"}


def _load_pet_manifest(directory: Path):
    manifest_path, raw = _pet_pack_files._read_manifest(directory)
    return _pet_manifest._load_manifest(raw, manifest_path, is_bundled=False)


@pytest.fixture(params=["pet.json", "addon.json"])
def video_manifest(request, tmp_path):
    manifest = dynamic_manifest()
    pet_dir = write_manifest(tmp_path, manifest)
    if request.param == "pet.json":
        directory = pet_dir
        atlas_key = "character"

        def load():
            return _load_pet_manifest(directory)
    else:
        base = _load_pet_manifest(pet_dir)
        directory = tmp_path / "motion-addon"
        directory.mkdir()
        atlas_key = "addonMotion"
        action = manifest["actions"]["hello"]
        action["layers"][0].update(atlas=atlas_key, row=0)
        manifest = {
            "schemaVersion": 1,
            "petId": base.pet_id,
            "addonId": directory.name,
            "displayName": "Video addon fixture",
            "atlases": {atlas_key: {"path": "addon.webp", "cellWidth": 192, "cellHeight": 208}},
            "actions": {"addonWave": action},
        }

        def load():
            return apply_addon_pack(base, directory)

    atlas = manifest["atlases"][atlas_key]
    atlas["rowStrips"] = [atlas["path"]]
    (directory / atlas["path"]).write_bytes(b"fixture")

    def write_and_load(video):
        atlas["video"] = video
        (directory / request.param).write_text(json.dumps(manifest), encoding="utf-8")
        return load()

    return directory, atlas_key, write_and_load


def test_video_atlas_manifest_defaults_and_fallback(video_manifest):
    directory, key, load = video_manifest
    video_path = directory / "motion.mp4"
    video_path.write_bytes(b"video")

    definition = load(_VIDEO)
    atlas = next(atlas for atlas in definition.atlases if atlas.key == key)
    assert atlas.path.suffix == ".webp"
    assert atlas.row_strips == (atlas.path,)
    assert atlas.video == VideoAtlasDefinition(video_path, "hevc")
    assert video_path in _pet_pack_files._declared_pack_files(definition)


@pytest.mark.parametrize("suffix", ["bin", "hitmask"])
def test_video_atlas_manifest_explicit_metadata(video_manifest, suffix):
    directory, key, load = video_manifest
    video_path = directory / "motion.mp4"
    hitmask_path = directory / f"motion.{suffix}"
    video_path.write_bytes(b"video")
    hitmask_path.write_bytes(b"mask")

    definition = load(dict(
        _VIDEO, codec="av1", layout="stackedPremulAlpha", bitDepth=10, colorRange="limited",
        fps=59.94, frameCount=240, hitmask=hitmask_path.name,
    ))
    atlas = next(atlas for atlas in definition.atlases if atlas.key == key)
    assert atlas.video == VideoAtlasDefinition(
        video_path, "av1", bit_depth=10, color_range="limited", fps=59.94, frame_count=240,
        hitmask_path=hitmask_path,
    )
    assert hitmask_path in _pet_pack_files._declared_pack_files(definition)


@pytest.mark.parametrize(("video", "error"), [
    (None, "must be an object"),
    ({"path": "motion.mp4"}, "path and codec"),
    (dict(_VIDEO, unexpected=True), "unknown fields"),
    (dict(_VIDEO, path="../motion.mp4"), "path must be a bare"),
    (dict(_VIDEO, path=r"dir\motion.mp4"), "path must be a bare"),
    (dict(_VIDEO, path="motion.webm"), "path must be a bare"),
    (dict(_VIDEO, codec="vp9"), "codec must be"),
    (dict(_VIDEO, layout="sideBySide"), "layout must be"),
    (dict(_VIDEO, bitDepth=9), "bitDepth must be"),
    (dict(_VIDEO, bitDepth=8.0), "bitDepth must be"),
    (dict(_VIDEO, colorRange="auto"), "colorRange must be"),
    (dict(_VIDEO, fps=True), "fps must be"),
    (dict(_VIDEO, fps=0), "fps must be"),
    (dict(_VIDEO, fps=float("inf")), "fps must be"),
    (dict(_VIDEO, frameCount=0), "frameCount must be"),
    (dict(_VIDEO, frameCount=1.5), "frameCount must be"),
    (dict(_VIDEO, hitmask="../hit.bin"), "hitmask must be a bare"),
    (dict(_VIDEO, hitmask="hit.png"), "hitmask must be a bare"),
])
def test_video_atlas_manifest_rejects_invalid_metadata(video_manifest, video, error):
    _, _, load = video_manifest
    with pytest.raises(ValueError, match=error):
        load(video)


@pytest.mark.parametrize(("field", "filename"), [("path", "motion.mp4"), ("hitmask", "motion.bin")])
def test_video_atlas_manifest_rejects_missing_empty_and_linked_files(
    video_manifest, monkeypatch, field, filename,
):
    directory, _, load = video_manifest
    path = directory / filename
    video = dict(_VIDEO, **{field: filename})
    if field == "hitmask":
        (directory / "motion.mp4").write_bytes(b"video")

    with pytest.raises(ValueError, match=rf"video\.{field} file is missing"):
        load(video)
    path.touch()
    with pytest.raises(ValueError, match=rf"video\.{field} file is empty"):
        load(video)

    original_stat = Path.stat

    def symlink_stat(self, *, follow_symlinks=True):
        if self == path and not follow_symlinks:
            return SimpleNamespace(st_mode=stat.S_IFLNK, st_size=1)
        return original_stat(self, follow_symlinks=follow_symlinks)

    monkeypatch.setattr(Path, "stat", symlink_stat)
    with pytest.raises(ValueError, match=rf"video\.{field} file cannot be a link"):
        load(video)


def test_video_atlas_manifest_enforces_file_and_total_budgets(video_manifest, monkeypatch):
    directory, _, load = video_manifest
    (directory / "motion.mp4").write_bytes(b"video test payload")
    (directory / "motion.bin").write_bytes(b"mask")
    video = dict(_VIDEO, hitmask="motion.bin")

    with monkeypatch.context() as patch:
        patch.setattr(_pet_pack_files, "_MAX_SINGLE_ATLAS_FILE_BYTES", 12)
        with pytest.raises(ValueError, match=r"encoded atlas motion\.mp4 may be at most"):
            load(video)

    monkeypatch.setattr(_pet_manifest, "_MAX_ATLAS_BYTES", 26)
    with pytest.raises(ValueError, match="encoded atlas files may total at most"):
        load(video)


def test_video_atlas_schema_requires_fallback_and_strict_metadata():
    schema_path = Path(__file__).resolve().parents[1] / "schemas" / "pet-pack.schema.json"
    schema = json.loads(schema_path.read_text(encoding="utf-8"))
    validator = Draft202012Validator(schema)
    manifest = dynamic_manifest()
    atlas = manifest["atlases"]["character"]

    atlas["video"] = dict(_VIDEO, codec="h264", hitmask="motion.hitmask")
    validator.validate(manifest)
    atlas["video"]["unexpected"] = True
    assert not validator.is_valid(manifest)
    del atlas["video"]["unexpected"]
    del atlas["path"]
    assert not validator.is_valid(manifest)


def test_hitmask_roundtrip_and_frame_stride(tmp_path):
    encoded = CompactHitmask.encode_frames([[True, False, False], [False, True, False]], 3, 1, scale_div=4)
    path = tmp_path / "atlas.hitmask"
    path.write_bytes(encoded)
    mask = CompactHitmask.load(path)
    assert mask == CompactHitmask.from_bytes(encoded)
    assert mask.hit_test(0, 0, 0) and mask.hit_test(0, 0.99, 0, mirrored=True)
    assert mask.hit_test(1, 0.5, 0.7) and not mask.hit_test(1, 0, 0)
    assert not mask.hit_test(2, 0, 0) and not mask.hit_test(-1, 0, 0)
    assert not mask.hit_test(0, 1, 0, mirrored=True)
    assert not CompactHitmask.load(tmp_path / "missing.bin").hit_test(0, 0.5, 0.5)


def test_video_decode_mode_settings_and_display_switch(qapp, tmp_path, qtbot):
    store = SettingsStore(tmp_path / "settings.ini")
    store.save(replace(AppSettings(), video_decode_mode="webp_only"))
    assert store.load().video_decode_mode == "webp_only"
    store.save(replace(AppSettings(), video_decode_mode="unknown"))
    assert store.load().video_decode_mode == "auto"
    app, memory, *_ = _controller(qapp)
    try:
        hub = app.ui.open_hub("display")
        qtbot.waitUntil(hub.isVisible)
        summary = hub.page.findChild(QLabel, "displayResVideo")
        # A cold hardware probe publishes its result via a queued Qt signal.
        expected = probe_hardware_capabilities().summary_label
        qtbot.waitUntil(lambda: expected in summary.text())
        hub.page.findChild(QPushButton, "video_decode_mode_webp_only").click()
        assert app.settings.video_decode_mode == memory.saved[-1].video_decode_mode == "webp_only"
        assert app.window._video_decode_mode == "webp_only"
        app.dispatch_menu(MenuCommand("video_decode_mode", "auto"))
        assert app.window._video_decode_mode == "auto"
        with pytest.raises(ValueError):
            app.dispatch_menu(MenuCommand("video_decode_mode", "invalid"))
    finally:
        app.shutdown()


def _video_pet(root: Path, *, codec="av1", count=32, hitmask=True):
    manifest = dynamic_manifest()
    actions = manifest["actions"]
    actions["takeoffRight"] = dict(actions["hello"], repeatCount=1)
    actions["landRight"] = dict(actions["manualShowcase"], repeatCount=1)
    actions["moveRight"] = dict(actions["walkRight"], loop=False, repeatCount=1,
                                takeoffAction="takeoffRight", landAction="landRight")
    video = {"path": "motion.mp4", "codec": codec, "frameCount": count}
    if hitmask:
        video["hitmask"] = "motion.bin"
    manifest["atlases"]["character"]["video"] = video
    directory = write_manifest(root, manifest)
    assert dynamic_atlas().save(str(directory / "spritesheet.webp"), "WEBP", 100)
    (directory / "motion.mp4").write_bytes(b"fixture")
    if hitmask:
        (directory / "motion.bin").write_bytes(CompactHitmask.encode_frames([b"\x80"] * count, 2, 1))
    sortie = PetSequenceDefinition("flightSortie", "Flight", True, (
        PetSequenceStep("moveRight", 2, 0, None, True),
        PetSequenceStep("landRight", 1, 0, None, True),
    ))
    return replace(_load_pet_manifest(directory), sequences=(sortie,))


class _Presenter:
    active = video_support_enabled = True
    video_active = False
    d3d_device = 42
    fail = False

    def __init__(self):
        self.webps = []
        self.draws = []

    def present(self, image, *, mirrored):
        assert not image.isNull()
        self.webps.append((image, mirrored))
        self.video_active = False
        return True

    def present_video_frame(self, texture, subresource, **options):
        if self.fail:
            raise RuntimeError("device lost")
        self.draws.append((texture, subresource, options))
        self.video_active = True
        return True

    def close(self):
        self.active = False

    def hide(self):
        pass

    def sync_geometry(self, **kwargs):
        pass

    def repair_zorder(self):
        pass

    def set_click_through(self, value):
        pass


@pytest.fixture
def playback(qapp, tmp_path, monkeypatch):
    DEFAULT_VIDEO_BREAKER.reset()
    calls = SimpleNamespace(closed=0, opened=0, seeks=0, released=[], frames=[], error=None, hardware=True)
    calls.can_read = Event()
    calls.can_read.set()
    calls.reading = Event()

    class Reader:
        def __init__(self, *args, **kwargs):
            calls.opened += 1
            if calls.error == "open":
                raise HardwareVideoFallbackError("open failed")
            self.position = 0

        def __enter__(self):
            return self

        def __exit__(self, *args):
            calls.closed += 1

        def read_next_frame(self):
            calls.reading.set()
            assert calls.can_read.wait(5)
            if calls.error == "read":
                raise HardwareVideoFallbackError("CPU buffer")
            if calls.error == "asset":
                raise _video_playback.VideoAssetError("unreadable clip")
            index = self.position
            self.position += 1
            calls.frames.append(index)
            return SimpleNamespace(texture=index, subresource_index=index % 3, width=192, height=416,
                                   is_p010=False, release=lambda: calls.released.append(index))

        def seek_start(self):
            calls.seeks += 1
            self.position = 0

    monkeypatch.setattr(_video_playback, "retain_device", lambda device: device)
    monkeypatch.setattr(_video_playback, "release", lambda device: None)
    monkeypatch.setattr(_video_playback, "can_use_hardware_video", lambda *a, **kw: calls.hardware)
    monkeypatch.setattr(_video_playback, "MFVideoAtlasReader", Reader)
    definition = _video_pet(tmp_path)
    app, *_ = _controller(
        qapp, settings=AppSettings(pet_id=definition.pet_id, gaze_enabled=False, sound_enabled=False),
        window_factory=lambda catalog: PetWindow(catalog, use_window_mask=False),
        pet_registry=_StaticPetRegistry(definition),
    )
    pet = app.primary_instance
    window = pet.window
    window.show()
    presenter = _Presenter()
    try:
        yield pet, presenter, calls
    finally:
        calls.can_read.set()
        app.shutdown()
        DEFAULT_VIDEO_BREAKER.reset()


@pytest.mark.parametrize("condition", ["no_hardware", "no_device", "webp_only", "tripped", "open", "read"])
def test_webp_fallback_is_presented_for_the_requested_pose(playback, qtbot, condition):
    pet, presenter, calls = playback
    if condition == "no_hardware":
        calls.hardware = False
    elif condition == "no_device":
        presenter.video_support_enabled = False
    elif condition == "webp_only":
        pet.window.set_video_decode_mode("webp_only")
    elif condition == "tripped":
        DEFAULT_VIDEO_BREAKER.record_failure("av1", "earlier failure")
    else:
        calls.error = condition
    pet.window._dcomp = presenter
    frame = pet.catalog.rendered_frame("rest", 1)
    pet.window.set_frame(frame, 100)
    if condition in ("open", "read"):
        qtbot.waitUntil(lambda: DEFAULT_VIDEO_BREAKER.is_tripped("av1"))
        qtbot.waitUntil(lambda: pet.window._video is None)
    else:
        assert calls.opened == 0
    assert presenter.webps and not presenter.draws
    assert pet.window.current_frame.identity == frame.identity
    assert pet.window.frame_presented and not pet.window.video_hw_active
    assert pet.window.body_hit_test(QPointF(5, 5))


def test_first_decode_displays_prepared_idle_pose_without_waiting_or_reading(playback, monkeypatch, qtbot):
    pet, presenter, calls = playback
    window, catalog = pet.window, pet.catalog
    window._dcomp = presenter
    calls.can_read.clear()
    frame = catalog.rendered_frame("rest", 1)
    key = (pet.pet_id, "cell", "character", 0, 1, 1000)
    monkeypatch.setattr(catalog, "strip_surface_key", lambda *args: key)
    cached = Mock(return_value=(frame, frame.image, None))
    monkeypatch.setattr(pet._preloader, "cached_frame", cached)
    monkeypatch.setattr(pet, "_queue_strip_batches", Mock(side_effect=AssertionError("speculative decode")))
    monkeypatch.setattr(catalog, "rendered_frame", Mock(side_effect=AssertionError("cold read")))
    assert pet._show_action_frame("rest", 1)
    assert window.video_starting and window.is_video_pending_for("rest", 1)
    assert window.current_frame.identity == frame.identity and window.frame_presented
    assert presenter.webps and not presenter.draws
    assert cached.call_args.args[0] == key
    assert pet._stream_request is None
    calls.can_read.set()
    qtbot.waitUntil(lambda: window.video_hw_active)
    assert not window.video_starting
    assert window._video.index == catalog.video_cell("rest", 1)[1]


@pytest.mark.parametrize("cached", [False, True])
def test_late_idle_reuses_only_a_ready_surface_and_reclaims_the_exact_video_cell(
    playback, monkeypatch, qtbot, cached,
):
    pet, presenter, calls = playback
    window, catalog = pet.window, pet.catalog
    window._dcomp = presenter
    calls.can_read.clear()
    assert window.video_pose("rest", 0, "full") is None
    qtbot.waitUntil(calls.reading.is_set)
    worker = window._video
    first = catalog.video_cell("rest", 0)[1]
    with worker._condition:
        worker._ready[first] = SimpleNamespace(
            texture=123, subresource_index=0, width=192, height=416, is_p010=False, release=Mock(),
        )
    pose = window.video_pose("rest", 0, "full")
    window.set_frame(pose, 100)
    assert window.video_hw_active and not window.video_starting
    assert not window.can_show_cached_idle("walkRight", "full")
    target = catalog.video_cell("rest", 1)
    window._video_opening_target = target
    assert not window.can_show_cached_idle("rest", "full")
    window._video_opening_target = None

    ready = catalog.rendered_frame("rest", 1)
    key = (pet.pet_id, "cell", "character", 0, 1, 1000)
    monkeypatch.setattr(catalog, "strip_surface_key", lambda *args: key)
    lookup = Mock(return_value=(ready, ready.image, None) if cached else None)
    monkeypatch.setattr(pet._preloader, "cached_frame", lookup)
    monkeypatch.setattr(pet, "_queue_strip_batches", Mock(side_effect=AssertionError("speculative decode")))
    monkeypatch.setattr(catalog, "rendered_frame", Mock(side_effect=AssertionError("cold read")))
    assert pet._show_action_frame("rest", 1) is cached
    assert lookup.call_args.args[0] == key
    assert window.current_frame.identity == (ready if cached else pose).identity
    assert window.is_video_pending_for("rest", 1) and worker.index == first
    assert bool(presenter.webps) is cached
    calls.can_read.set()
    qtbot.waitUntil(lambda: worker.has_ready(target[1]))
    assert pet._show_action_frame("rest", 1)
    assert window.video_hw_active and worker.index == target[1]
    assert presenter.draws[-1][0] == target[1]


def test_compositor_runs_while_waiting_for_a_walk_but_never_drives_movement(playback, monkeypatch):
    pet, presenter, _ = playback
    pet.window._dcomp = presenter
    pet._playback.start("rest", pet._now_ms())
    pose = Mock(return_value=pet.catalog.rendered_frame("rest", 0))
    clock = object()
    monkeypatch.setattr(pet._playback, "idle_clock", lambda app: clock)
    monkeypatch.setattr(pet.window, "video_pose", pose)
    monkeypatch.setattr(pet, "_show_frame", Mock())
    monkeypatch.setattr(pet, "_in_playback_tick", True)

    def idle_clock():
        assert pet._show_action_frame("rest", 0, loop=True)
        return pose.call_args.kwargs["idle_clock"]

    pet.behavior.set_wander_enabled(False)
    assert idle_clock() is clock
    pet.behavior.set_wander_enabled(True)
    assert idle_clock() is clock
    monkeypatch.setattr(pet._motion, "target", object())
    assert idle_clock() is None
    pet._motion.target = None
    pet.behavior.request_gaze(90)
    assert idle_clock() is None
    pet.behavior.request_gaze(None)
    assert idle_clock() is clock
    pet.behavior.begin_drag()
    assert idle_clock() is None


def test_warming_video_preserves_the_normal_resident_fallback_horizon(playback, monkeypatch):
    pet, presenter, calls = playback
    window, catalog = pet.window, pet.catalog
    window._dcomp = presenter
    calls.can_read.clear()
    assert window.video_pose("rest", 0, "full") is None and window.video_starting
    plans = Mock(return_value=())
    monkeypatch.setattr(catalog, "upcoming_strip_batch_plans", plans)
    monkeypatch.setattr(catalog, "strip_surface_key",
                        lambda action, i, quality: (pet.pet_id, "cell", "character", i // 2, i % 2, 1000))
    for action, index in (("rest", 1), ("rest", 2), ("walkRight", 1)):
        assert pet._queue_strip_horizon(action, index, 100, 1, "full", resident=True)
        assert "horizon_rows" not in plans.call_args.kwargs
    window.set_video_decode_mode("webp_only")
    assert pet._queue_strip_horizon("rest", 1, 100, 1, "full", resident=True)
    assert "horizon_rows" not in plans.call_args.kwargs


def test_idle_backup_replaces_the_worker_horizon_and_respects_budget(playback, monkeypatch):
    pet, _, _ = playback
    catalog = pet.catalog
    allow = Mock(return_value=False)
    monkeypatch.setattr(catalog, "prefers_resident_surfaces", allow)
    selected = Mock()
    monkeypatch.setattr(pet, "_request_strip_row", selected)
    monkeypatch.setattr(catalog, "strip_surface_key",
                        lambda *args: (pet.pet_id, "cell", "character", 8, 7, 1000))

    def rows(*args, **options):
        assert options["horizon_rows"] == 2 and options["loop"]
        options["horizon_out"].extend([("character", 8), ("character", 9)])
        return (("character", 8, 7), ("character", 9, 0))

    plan = Mock(side_effect=rows)
    monkeypatch.setattr(catalog, "upcoming_strip_batch_plans", plan)
    pet._prime_idle_gap("rest", 63, "full")
    plan.assert_not_called()
    allow.return_value = True
    pet._preloader.prune_strip_batches([("unrelated",)])
    pet._prime_idle_gap("rest", 63, "full")
    assert plan.call_count == 1 and selected.call_count == 2
    valid = pet._preloader._valid_strip_keys
    for i, call in enumerate(selected.call_args_list):
        action, atlas, row, col, scale, dpr, quality = call.args
        assert (row, col) == ((8, 7), (9, 0))[i]
        assert call.kwargs["resident"] and call.kwargs["urgent"] is (i == 0)
        key = pet._strip_job_key(action, None, atlas, row, scale, dpr, quality, pet._cap_to_native(action))
        assert key in valid
    assert len(valid) == 2
    # A fully cached backup must not retire other useful work.
    pet._preloader.prune_strip_batches([("in use",)])
    plan.side_effect = None
    plan.return_value = ()
    pet._prime_idle_gap("rest", 63, "full")
    assert pet._preloader._valid_strip_keys == {("in use",)}
    assert selected.call_count == 2


def test_idle_backup_only_primes_the_visible_playing_clip(playback, qtbot, monkeypatch):
    pet, presenter, _ = playback
    window, catalog = pet.window, pet.catalog
    window._dcomp = presenter
    qtbot.waitUntil(lambda: window.video_pose("rest", 0, "full") is not None)
    window.set_frame(window.video_pose("rest", 0, "full"), 100)
    worker = window._video
    hint = Mock(return_value=2)
    monkeypatch.setattr(worker, "take_idle_fallback", hint)
    prime = Mock()
    monkeypatch.setattr(pet, "_prime_idle_gap", prime)
    target = catalog.video_cell("rest", 0)
    for field in ("_video_opening_target", "_video_pose_target"):
        monkeypatch.setattr(window, field, target)
        assert window.take_idle_fallback("rest", 0) is None
        monkeypatch.setattr(window, field, None)
    hint.assert_not_called()
    assert window.take_idle_fallback("walkRight", 0) is None
    monkeypatch.setattr(catalog, "pack_tier", "uhd")
    monkeypatch.setattr(pet, "_in_playback_tick", True)
    monkeypatch.setattr(pet, "_preview_scale_percent", 100)
    assert pet._show_action_frame("rest", 0)
    prime.assert_not_called()
    monkeypatch.setattr(pet, "_preview_scale_percent", None)
    assert pet._show_action_frame("rest", 0)
    prime.assert_called_once_with("rest", 2, pet._effects_quality())
    assert worker.index == target[1] and window.video_hw_active


def test_video_pose_advances_mirrors_loops_and_falls_back_on_present(playback, qtbot):
    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter
    window.set_frame(pet.catalog.rendered_frame("walkLeft", 0), 100)
    anchor = window.global_anchor()
    qtbot.waitUntil(lambda: window.video_hw_active)
    assert presenter.draws[-1][0] == 8 and presenter.draws[-1][2]["mirror"]
    assert window.body_hit_test(QPointF(180, 20))
    assert not window.body_hit_test(QPointF(20, 20))
    assert window._capture_body_hit(QPointF(180, 20), (180, 20)).nx < 0.1
    sampler = ProcessResourceSampler()
    try:
        assert sampler.sample(pet.host).video_hw_active
    finally:
        sampler.close()
    qtbot.waitUntil(lambda: 10 in calls.frames)
    with window.presentation_tick():
        assert pet._show_action_frame("walkLeft", 2)
    assert window.current_frame.image.isNull()  # No WebP read or upload on an exact GPU hit.
    assert presenter.draws[-1][0] == 10
    assert window.global_anchor() == anchor
    pose = window.current_frame
    window.set_frame(pose, 150)
    assert window.global_anchor() == anchor
    assert window.body_hit_test(QPointF(260, 25))
    window.video_pose("walkLeft", 0, "full")
    qtbot.waitUntil(lambda: window.video_pose("walkLeft", 0, "full") is not None)
    assert calls.seeks == 1
    presenter.fail = True
    assert pet._show_action_frame("walkLeft", 0)
    assert window.frame_presented and not window.video_hw_active
    assert window.current_frame.identity[1:4] == ("walkLeft", "full", 0)
    assert window.body_hit_test(QPointF(186, 5))
    assert DEFAULT_VIDEO_BREAKER.failure_reason("av1") == "device lost"
    qtbot.waitUntil(lambda: calls.closed == 1)
    assert sorted(calls.frames) == sorted(calls.released)
    assert calls.opened == 1


def test_compatibility_switch_releases_current_sample(playback, qtbot):
    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter
    window.set_frame(pet.catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(lambda: window.video_hw_active)
    qtbot.waitUntil(lambda: window.video_pose("rest", 1, "full") is not None)
    assert pet._show_action_frame("rest", 1)
    pet.host.dispatch_menu(MenuCommand("video_decode_mode", "webp_only"))
    qtbot.waitUntil(lambda: calls.closed == 1)
    assert not window.video_hw_active and not window.current_frame.image.isNull()
    assert presenter.webps and window.body_hit_test(QPointF(5, 5))
    assert not DEFAULT_VIDEO_BREAKER.is_tripped("av1")


def test_late_mask_and_shared_breaker_refresh_a_stationary_pose(playback, qtbot):
    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter
    calls.can_read.clear()
    window.set_frame(pet.catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(calls.reading.is_set)
    cursor = window.body_global_rect().topLeft() + QPointF(25, 25)
    pet._presentation.refresh_hover_snapshot(cursor)
    assert not pet._presentation.hover_snapshot.hit_test()
    assert presenter.webps and not presenter.draws
    calls.can_read.set()
    qtbot.waitUntil(lambda: window.video_hw_active)
    pet._presentation.refresh_hover_snapshot(cursor)
    assert pet._presentation.hover_snapshot.hit_test()
    qtbot.waitUntil(lambda: window.video_pose("rest", 1, "full") is not None)
    assert pet._show_action_frame("rest", 1)
    assert window.current_frame.image.isNull()
    DEFAULT_VIDEO_BREAKER.record_failure("av1", "another window lost the device")
    window._poll_dcomp_state()
    qtbot.waitUntil(lambda: calls.closed == 1)
    assert not window.video_hw_active and window.frame_presented
    assert not window.current_frame.image.isNull()
    pet._presentation.refresh_hover_snapshot(cursor)
    assert not pet._presentation.hover_snapshot.hit_test()
    assert window.body_hit_test(QPointF(5, 5))


def test_invalid_optional_mask_keeps_webp_input_without_tripping_the_decoder(playback, qtbot, monkeypatch):
    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter

    def invalid_mask(path):
        raise ValueError("corrupt DCHM")

    monkeypatch.setattr(CompactHitmask, "load", invalid_mask)
    window.set_frame(pet.catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(lambda: window.video_hw_active)
    assert not DEFAULT_VIDEO_BREAKER.is_tripped("av1")
    assert window.video_pose("rest", 0, "full") is None
    assert window.body_hit_test(QPointF(5, 5))
    assert not window.body_hit_test(QPointF(25, 25))
    window.release_video()
    qtbot.waitUntil(lambda: calls.closed == 1)


def test_decoder_handoff_waits_for_the_old_reader_without_blocking_webp(playback, qtbot):
    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter
    calls.can_read.clear()
    window.set_frame(pet.catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(calls.reading.is_set)
    window.set_video_decode_mode("webp_only")
    window.set_video_decode_mode("auto")
    window.set_frame(pet.catalog.rendered_frame("rest", 1), 100)
    assert presenter.webps and not presenter.draws
    assert window.frame_presented and calls.opened == 1
    calls.can_read.set()
    qtbot.waitUntil(lambda: window.video_hw_active)
    assert calls.opened == 2 and calls.closed == 1
    assert presenter.draws[-1][0] == 1
    window.release_video()
    qtbot.waitUntil(lambda: calls.closed == 2)
    assert sorted(calls.frames) == sorted(calls.released)


def test_gpu_only_failure_preserves_the_presentation_callback(playback, qtbot):
    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter
    window.set_frame(pet.catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(lambda: window.video_hw_active)
    qtbot.waitUntil(lambda: window.video_pose("rest", 1, "full") is not None)
    commits = []
    with window.presentation_tick():
        assert pet._show_action_frame("rest", 1)
        assert window.current_frame.image.isNull()
        pet._after_frame_presented(lambda: commits.append(window.current_frame.identity[3]))
        presenter.fail = True
    assert commits == [1] and not window.current_frame.image.isNull()
    qtbot.waitUntil(lambda: calls.closed == 1)


def test_failed_webp_recovery_keeps_the_safe_pose_from_the_error_handler(playback, qtbot, monkeypatch):
    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter
    idle = pet.catalog.rendered_frame("rest", 0)
    window.set_frame(idle, 100)
    qtbot.waitUntil(lambda: window.video_hw_active)
    qtbot.waitUntil(lambda: window.video_pose("rest", 1, "full") is not None)
    assert pet._show_action_frame("rest", 1)
    assert window.current_frame.image.isNull()

    def unavailable(_frame):
        raise AtlasFrameError("character", OSError("asset removed during playback"))

    monkeypatch.setattr(pet.catalog, "rehydrate_frame", unavailable)
    window.atlas_error_handler = lambda _error: window.set_frame(idle, 100)
    window.set_video_decode_mode("webp_only")
    assert window.current_frame.identity == idle.identity
    assert window.frame_presented and window.body_hit_test(QPointF(5, 5))
    qtbot.waitUntil(lambda: calls.closed == 1)


def test_video_cells_follow_frame_map_and_skip_unsupported_layers(playback, monkeypatch):
    pet, _, _ = playback
    catalog = pet.catalog
    action = catalog.definition("walkLeft")
    layer = replace(action.layers[0], frame_map=(2, 0, 2, None, 1))
    monkeypatch.setitem(catalog._action_map, "walkLeft", replace(action, layers=(layer,)))
    assert catalog.video_cell("walkLeft", 0)[1] == 10
    assert catalog.video_cell("walkLeft", 1)[1] == 8
    assert catalog.video_cell("walkLeft", 3) is None
    for layers in ((layer, layer), (replace(layer, opacity_percent=0),)):
        monkeypatch.setitem(catalog._action_map, "walkLeft", replace(action, layers=layers))
        assert catalog.video_cell("walkLeft", 0) is None


_BENCH = Path(os.environ.get(
    "DESKTOP_COMPANION_VIDEO_BENCH",
    Path.home() / ".gemini/antigravity/brain/778ca637-943c-4312-8e7a-270d169b7377/scratch/phase1_video_bench",
))


@pytest.fixture
def native_window(qtbot):
    if sys.platform != "win32" or QGuiApplication.platformName() != "windows":
        pytest.skip("Requires the native Windows Qt platform")
    catalog = AnimationCatalog.load_default()
    window = PetWindow(catalog, use_window_mask=False, enable_dcomp=True)
    qtbot.addWidget(window)
    window.set_frame(catalog.rendered_frame(catalog.idle_action, 0), 100)
    window.show()
    if not window.hardware_accelerated or not window._dcomp.video_support_enabled:
        pytest.skip("No DComp video-capable D3D11 device")
    presenter = window._dcomp
    assert presenter.d3d_device and presenter.d3d_context and not presenter.video_active
    assert presenter._video_shader is None
    try:
        yield window
    finally:
        window.close()
        assert not presenter.d3d_device and not presenter.d3d_context


def _decode_and_present(window, path, codec, depth, count, size):
    presenter = window._dcomp
    profile = probe_hardware_capabilities(presenter.d3d_device)
    # Try actual negotiation even on systems where the Store codec is missing.
    try:
        reader = MFVideoAtlasReader(path, presenter.d3d_device, codec=codec, bit_depth=depth)
    except HardwareVideoFallbackError as error:
        if f"{codec}_{depth}" not in profile.hw_codecs:
            assert window.frame_presented and not presenter.video_active
            pytest.skip(f"{codec} {depth}-bit unavailable on this account: {error}")
        raise
    with reader:
        assert (reader.width, reader.height) == size
        timestamps = []
        for i in range(count):
            with reader.read_next_frame() as frame:
                assert frame.texture and frame.sample and frame.is_p010 == (depth == 10)
                timestamps.append(frame.timestamp_100ns)
                assert presenter.present_video_frame(
                    frame.texture, frame.subresource_index, content_w=frame.width,
                    content_h=frame.height // 2, dst_w=256, dst_h=144,
                    is_p010=frame.is_p010, full_range=depth == 8, mirror=bool(i % 2),
                )
                assert presenter.video_active
            frame.release()
            assert not frame.texture and not frame.sample
        assert timestamps == sorted(timestamps)
        if count == 8:
            assert reader.read_next_frame() is None
        reader.seek_start()
        with reader.read_next_frame() as first:
            assert first.timestamp_100ns == timestamps[0]
    reader.close()
    assert presenter.present(window.current_frame.image)
    assert not presenter.video_active


@pytest.mark.parametrize(("codec", "quality"), [("av1", 24), ("hevc", 22), ("h264", 20)])
def test_native_phase1_dxgi_frames(native_window, codec, quality):
    path = _BENCH / f"reincarnation_{codec}_nvenc_cq{quality}.mp4"
    if not path.is_file():
        pytest.skip(f"No Phase 1 {codec} sample")
    _decode_and_present(native_window, path, codec, 8, 40, (2560, 2880))


@pytest.fixture
def ten_bit_mp4(tmp_path):
    ffmpeg = shutil.which("ffmpeg")
    if not ffmpeg:
        pytest.skip("ffmpeg required to generate a 10-bit test stream")
    path = tmp_path / "p010.mp4"
    subprocess.run([
        ffmpeg, "-loglevel", "error", "-nostdin", "-f", "lavfi", "-i", "testsrc2=s=256x256:r=60",
        "-frames:v", "8", "-pix_fmt", "yuv420p10le", "-c:v", "libx265", "-preset", "ultrafast",
        "-tag:v", "hvc1", "-x265-params", "log-level=error:bframes=0", str(path),
    ], check=True, timeout=30)
    return path


def test_native_hevc_main10_to_p010(native_window, ten_bit_mp4):
    _decode_and_present(native_window, ten_bit_mp4, "hevc", 10, 8, (256, 256))


@pytest.mark.skipif(sys.platform != "win32", reason="Requires Windows Media Foundation")
@pytest.mark.parametrize("native", [False, True])
def test_video_surface_errors_leave_the_sample_owned_by_the_caller(monkeypatch, native):
    from shiyi_desktop_pet import _mf_video_decoder as decoder
    from shiyi_desktop_pet._video_native import (
        HRESULT, PPTR, PTR, UINT, MediaFoundation, check_hr, com_call, dll_function, release,
    )

    if not native:
        monkeypatch.setattr(decoder, "_native_plane", None)
    elif not decoder.native_sample_texture_available():
        pytest.skip("Optional D3D11 sample helper not built")
    reader = object.__new__(MFVideoAtlasReader)
    sample, buffer = PTR(), PTR()
    with MediaFoundation() as mf:
        make_sample = dll_function(mf.platform, "MFCreateSample", PPTR)
        make_buffer = dll_function(mf.platform, "MFCreateMemoryBuffer", UINT, PPTR)
        try:
            check_hr(make_sample(ctypes.byref(sample)), "MFCreateSample")
            with pytest.raises(OSError, match="IMFSample::GetBufferByIndex"):
                reader._get_gpu_frame(sample, 0)
            check_hr(make_buffer(128, ctypes.byref(buffer)), "MFCreateMemoryBuffer")
            check_hr(com_call(sample, 42, HRESULT, (PTR,), buffer), "IMFSample::AddBuffer")
            with pytest.raises(HardwareVideoFallbackError, match="CPU buffer") as failure:
                reader._get_gpu_frame(sample, 0)
            assert failure.value.__cause__.hresult == 0x80004002  # E_NOINTERFACE
            assert sample and buffer
        finally:
            release(sample)
            release(buffer)


@pytest.mark.skipif(sys.platform != "win32", reason="Windows COM calling convention")
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize(("texture", "sample"), [(True, True), (True, False), (False, True), (False, False)])
def test_gpu_frame_release_transfers_each_owned_reference_once(monkeypatch, native, texture, sample):
    from shiyi_desktop_pet import _mf_video_decoder as decoder
    from shiyi_desktop_pet._video_native import PTR, UINT

    if not native:
        monkeypatch.setattr(decoder, "_native_release", None)
    elif decoder._native_release is None:
        pytest.skip("Optional D3D11 release helper not built")

    events = []

    @ctypes.WINFUNCTYPE(UINT, PTR)
    def drop(address):
        events.append((address, bool(frame.texture), bool(frame.sample)))
        # A driver callback must not be able to consume either reference twice.
        frame.release()
        return 0

    table = (PTR * 3)(None, None, ctypes.cast(drop, PTR).value)
    a, b = PTR(ctypes.addressof(table)), PTR(ctypes.addressof(table))
    t = ctypes.addressof(a) if texture else None
    s = ctypes.addressof(b) if sample else None
    frame = decoder.DecodedGpuFrame(PTR(t), 0, 0, 2, 4, False, PTR(s))
    frame.release()
    frame.release()
    assert not frame.texture and not frame.sample
    assert [e[0] for e in events] == [p for p in (t, s) if p is not None]
    if native:
        assert all(not held_texture and not held_sample for _, held_texture, held_sample in events)


def test_native_p010_texture_presentation_even_without_store_decoder(native_window, ten_bit_mp4):
    """Exercise real P010 IMFDXGIBuffer samples and plane views without a Store codec."""
    from shiyi_desktop_pet._mf_video_decoder import _ID3D11_TEXTURE2D
    from shiyi_desktop_pet._video_native import (
        BOOL, HRESULT, PGUID, PPTR, PTR, UINT, MediaFoundation, check_hr, com_call, dll_function, release,
    )
    from shiyi_desktop_pet._video_shader import _TextureDesc, _DXGI_SAMPLE_DESC, _DXGI_FORMAT_P010

    raw = subprocess.check_output([
        shutil.which("ffmpeg"), "-loglevel", "error", "-nostdin", "-i", str(ten_bit_mp4),
        "-f", "rawvideo", "-pix_fmt", "p010le", "-",
    ], timeout=30)
    size = 256 * 256 * 3
    assert len(raw) == size * 8
    presenter = native_window._dcomp
    desc = _TextureDesc(256, 256, 1, 2, _DXGI_FORMAT_P010, _DXGI_SAMPLE_DESC(1, 0))
    texture = PTR()
    try:
        hr = com_call(presenter.d3d_device, 5, HRESULT, (ctypes.POINTER(_TextureDesc), PTR, PPTR),
                      ctypes.byref(desc), None, ctypes.byref(texture))
        if hr < 0:
            pytest.skip("This GPU cannot create a P010 texture")
        # Only the fixture uploads pixels. The reader takes the exact same surface
        # and array index from each MF sample as it would receive from a decoder.
        reader = object.__new__(MFVideoAtlasReader)
        reader.width = reader.height = 256
        reader.is_p010 = True
        with MediaFoundation() as mf:
            create_buffer = dll_function(mf.platform, "MFCreateDXGISurfaceBuffer", PGUID, PTR, UINT, BOOL, PPTR)
            create_sample = dll_function(mf.platform, "MFCreateSample", PPTR)
            for i in range(8):
                data = raw[i * size:(i + 1) * size]
                com_call(presenter.d3d_context, 48, None, (PTR, UINT, PTR, ctypes.c_char_p, UINT, UINT),
                         texture, i % 2, None, data, 512, 0)
                sample, buffer = PTR(), PTR()
                try:
                    check_hr(create_buffer(ctypes.byref(_ID3D11_TEXTURE2D), texture, i % 2, 0, ctypes.byref(buffer)),
                             "MFCreateDXGISurfaceBuffer")
                    check_hr(create_sample(ctypes.byref(sample)), "MFCreateSample")
                    check_hr(com_call(sample, 42, HRESULT, (PTR,), buffer), "IMFSample::AddBuffer")
                    if i == 0:
                        reader.width = 257
                        with pytest.raises(HardwareVideoFallbackError, match="negotiated video layout"):
                            reader._get_gpu_frame(sample, 0)
                        reader.width = 256
                    with reader._get_gpu_frame(sample, i * 166667) as frame:
                        sample = PTR()  # DecodedGpuFrame now owns the sample.
                        assert frame.texture.value == texture.value and frame.subresource_index == i % 2
                        assert presenter.present_video_frame(
                            frame.texture, frame.subresource_index, content_w=256, content_h=128,
                            dst_w=256, dst_h=128, is_p010=frame.is_p010,
                            full_range=bool(i % 2), mirror=bool(i % 3),
                        )
                    assert not frame.texture and not frame.sample
                finally:
                    release(sample)
                    release(buffer)
        assert presenter.video_active
        assert not presenter.present_video_frame(
            texture, 2, content_w=256, content_h=128, dst_w=256, dst_h=128, is_p010=True,
        )
        assert presenter.present(native_window.current_frame.image)
    finally:
        release(texture)


def test_native_h264_worker_and_mode_switch(native_window, qtbot):
    path = _BENCH / "reincarnation_h264_nvenc_cq20.mp4"
    mask = _BENCH / "reincarnation_hitmask.bin"
    if not path.exists() or not mask.exists():
        pytest.skip("No Phase 1 H.264 and DCHM samples")
    window = native_window
    if "h264_8" not in probe_hardware_capabilities(window._dcomp.d3d_device).hw_codecs:
        pytest.skip("H.264 hardware decode is unavailable")
    catalog = window._catalog
    atlas = catalog._atlas_definitions["character"]
    video = VideoAtlasDefinition(path, "h264", frame_count=960, hitmask_path=mask)
    catalog._atlas_definitions["character"] = replace(atlas, video=video)
    catalog.has_video = True
    anchor = window.global_anchor()
    window.set_frame(catalog.rendered_frame(catalog.idle_action, 0), 100)
    decoder = window._video
    try:
        qtbot.waitUntil(lambda: window.video_hw_active, timeout=5000)
        for i in (1, 2, 4, 0):
            qtbot.waitUntil(lambda: window.video_pose(catalog.idle_action, i, "full") is not None)
            window.set_frame(window.video_pose(catalog.idle_action, i, "full"), 125)
            assert window.video_hw_active and window.global_anchor() == anchor
            assert window.current_frame.image.isNull()
            assert decoder.index == i
        window.set_video_decode_mode("webp_only")
        assert not window.video_hw_active and not window.current_frame.image.isNull()
        assert window.frame_presented
        qtbot.waitUntil(lambda: not decoder._worker.is_alive())
        assert decoder.frame is None and not decoder._ready and not decoder._device_ref
    finally:
        window.release_video()
        DEFAULT_VIDEO_BREAKER.reset()


@pytest.fixture
def flight(playback, qtbot, monkeypatch, tmp_path):
    pet, presenter, reader = playback
    window, catalog = pet.window, pet.catalog
    QGuiApplication.processEvents()  # Drain the initial show/resume notification.
    window._dcomp = presenter
    monkeypatch.setattr("shiyi_desktop_pet.hardware_capabilities.can_use_hardware_video", lambda *a, **kw: True)
    monkeypatch.setattr(catalog, "streams_action", lambda action: True)
    original_cell = catalog.video_cell
    other_path = tmp_path / "takeoff-and-rest.mp4"
    other_path.write_bytes(b"fixture")
    other = replace(original_cell("rest", 0)[0], path=other_path)

    def video_cell(action, index):
        video, cell = original_cell(action, index)
        return (other if action in {"takeoffRight", "rest"} else video), cell

    monkeypatch.setattr(catalog, "video_cell", video_cell)
    clock = SimpleNamespace(now=1000)
    monkeypatch.setattr(pet, "_now_ms", lambda: clock.now)
    monkeypatch.setattr(pet, "_current_screen_area", lambda: Rect(0, 0, 2000, 1000))
    monkeypatch.setattr(pet, "_started", True)
    pet._move_window(Point(100, 100))

    def wait_open(action):
        last = catalog.spec(action).frame_count - 1
        qtbot.waitUntil(lambda: pet._pending_transaction is None and pet.timeline.action == action
                        and window.video_hw_active and window._video.has_ready(video_cell(action, last)[1]))
        assert window._video_opening_target is None and pet.animation_timer.isActive()
        assert window.current_frame.identity[1:4:2] == (action, 0)
        assert presenter.draws[-1][0] == video_cell(action, 0)[1]

    def tick_at_boundary(offset=0):
        # The last cell is in lookahead. Hold the next decode until after the outer commit.
        reader.can_read.clear()
        pet.animation_timer.stop()
        spec = catalog.spec(pet.timeline.action)
        clock.now = pet.timeline.started_ms + spec.cycle_ms + spec.hold_ms + offset
        pet._animation_tick()

    return pet, presenter, reader, wait_open, tick_at_boundary


def _start_flight_wander(pet, phase):
    pet.behavior.set_wander_enabled(True)
    motion = pet._motion
    motion.action, motion.direction, motion.area = "moveRight", 1, pet._current_screen_area()
    motion.position = pet._pet_position()
    motion.target = Point(motion.position.x + 1, motion.position.y)
    pet._playback._start_wander_clip(pet, "takeoffRight" if phase == "takeoff" else "moveRight", phase)


def _assert_opening(pet, action):
    window = pet.window
    target = pet.catalog.video_cell(action, 0)
    assert pet._pending_transaction.video_opening and pet._pending_transaction.action == action
    assert window._video_opening_target == target == (window._video.video, window._video.target)
    assert window.is_video_opening_in_flight(action)
    assert not window.is_video_opening_in_flight(action, 1)
    assert not pet.animation_timer.isActive()


@pytest.mark.parametrize("live", [True, False])
def test_expired_opening_does_not_overwrite_an_animating_idle_with_a_short_prefix(
    flight, monkeypatch, live,
):
    pet, presenter, reader, _, _ = flight
    window = pet.window
    frame = pet.catalog.rendered_frame("rest", 0)
    window.set_frame(frame, 100)
    reader.can_read.clear()
    monkeypatch.setattr(pet, "_ready_surface", lambda *a, **kw: None)
    monkeypatch.setattr(pet, "_cached_idle_duration", lambda *a: 180)
    presenter._idle_atlas = SimpleNamespace(
        key=(frame.identity[:3], False, 0, (100, 100)), active=True, clock=object() if live else None,
        complete=True, motion={}, retired=False, spec=pet.catalog.spec("rest"),
        video=pet.catalog.video_cell("rest", 0)[0], index_now=lambda: 0,
    )
    pet.trigger_action("moveRight")
    _assert_opening(pet, "moveRight")
    pet._expire_video_opening(pet._pending_transaction)
    assert pet._pending_transaction is not None and not pet._pending_video_opening()
    assert pet._pending_idle_active() is not live
    repaint = Mock(return_value=True)
    monkeypatch.setattr(pet, "_show_cached_pose", repaint)
    pet._render_pending_idle(pet.timeline.started_ms + 900)
    assert repaint.called is not live


def test_arrival_preserves_same_mp4_landing_until_ready_then_returns_to_idle(flight, qtbot):
    pet, _, reader, wait_open, tick = flight
    _start_flight_wander(pet, "travel")
    wait_open("moveRight")
    tick(-1)
    assert pet.window.current_frame.identity[1:4:2] == ("moveRight", 4)
    _assert_opening(pet, "landRight")
    assert pet.window._video.video == pet.catalog.video_cell("moveRight", 0)[0]
    reader.can_read.set()
    wait_open("landRight")
    assert pet._motion.phase == "land"
    tick()
    reader.can_read.set()
    qtbot.waitUntil(lambda: pet.window.current_frame.identity[1] == "rest")
    assert pet.wander_target is None and pet.timeline.action == "rest"
    assert pet._pending_transaction is None and pet.animation_timer.isActive()


@pytest.mark.parametrize("fail", [False, True])
def test_matching_repaint_before_decoder_notification_still_completes_opening(flight, qtbot, fail):
    pet, presenter, reader, wait_open, tick = flight
    _start_flight_wander(pet, "travel")
    wait_open("moveRight")
    tick(-1)
    _assert_opening(pet, "landRight")
    window = pet.window
    worker = window._video
    wake = Mock()
    window.video_frame_available.connect(wake)
    window.set_frame(pet.catalog.rendered_frame("landRight", 0), pet.scale_percent)
    _assert_opening(pet, "landRight")
    webps = len(presenter.webps)
    presenter.fail = fail
    reader.can_read.set()
    if fail:
        qtbot.waitUntil(lambda: DEFAULT_VIDEO_BREAKER.is_tripped("av1"))
        assert window._video is None and len(presenter.webps) > webps
        qtbot.waitUntil(lambda: pet._pending_transaction is None and pet.timeline.action == "landRight")
        assert window.frame_presented and not window._scaled_image.isNull()
        assert window.current_frame.identity[1:4:2] == ("landRight", 0)
        assert pet._motion.phase == "land" and pet.animation_timer.isActive()
    else:
        wait_open("landRight")
    window._on_video_ready(worker)  # A duplicate notification cannot restart the clip.
    QGuiApplication.processEvents()
    wake.assert_called_once_with()


@pytest.mark.parametrize("fail", [False, True])
def test_ordinary_video_pose_claim_preserves_opening_wakeup(flight, qtbot, fail):
    pet, presenter, reader, wait_open, tick = flight
    window = pet.window
    _start_flight_wander(pet, "travel")
    wait_open("moveRight")
    tick(-1)
    _assert_opening(pet, "landRight")
    worker = window._video
    wake = Mock()
    window.video_frame_available.connect(wake)
    # Decode completes, but before the queued _on_video_ready runs, an unrelated
    # caller (e.g., speech sharing the same cell) claims video_pose() directly.
    window._video_ready.disconnect(window._on_video_ready)
    try:
        reader.can_read.set()
        target = worker.target
        qtbot.waitUntil(lambda: worker.has_ready(target))
    finally:
        window._video_ready.connect(window._on_video_ready, Qt.ConnectionType.QueuedConnection)
    pose = window.video_pose("landRight", 0, "full")
    assert pose is not None
    # Ordinary pose claims must not consume the pending opening reservation.
    _assert_opening(pet, "landRight")
    presenter.fail = fail
    window.set_frame(pose, pet.scale_percent)
    window._on_video_ready(worker)
    if fail:
        assert DEFAULT_VIDEO_BREAKER.is_tripped("av1") and window._video is None
        qtbot.waitUntil(lambda: pet._pending_transaction is None and pet.timeline.action == "landRight")
        assert window.frame_presented and not window._scaled_image.isNull()
        assert pet._motion.phase == "land" and pet.animation_timer.isActive()
    else:
        wait_open("landRight")
    QGuiApplication.processEvents()
    wake.assert_called_once_with()
    assert window._video_opening_target is None


@pytest.mark.parametrize("cancel", [False, True])
def test_matching_repaint_releases_worker_before_notification(flight, qtbot, cancel):
    pet, presenter, reader, wait_open, tick = flight
    window = pet.window
    _start_flight_wander(pet, "travel")
    wait_open("moveRight")
    tick(-1)
    _assert_opening(pet, "landRight")
    wake = Mock()
    window.video_frame_available.connect(wake)
    DEFAULT_VIDEO_BREAKER.record_failure("av1", "lost device")
    window.set_frame(pet.catalog.rendered_frame("landRight", 0), pet.scale_percent)
    assert window._video is None and window.frame_presented and presenter.webps
    if cancel:
        pet._cancel_playback_preload(resume_pacing=False, superseded=True)
    else:
        # A same-cell retry before the queued wakeup must keep the original reservation.
        assert window.prepare_video_opening("landRight", 0, "full") == (True, None)
    reader.can_read.set()
    QGuiApplication.processEvents()
    if cancel:
        wake.assert_not_called()
        assert pet.timeline.action == "moveRight"
    else:
        qtbot.waitUntil(lambda: pet._pending_transaction is None and pet.timeline.action == "landRight")
        wake.assert_called_once_with()
    assert window._video_opening_target is None


def test_cancel_after_queued_retry_allows_displayed_cell_to_repaint(flight, qtbot, monkeypatch):
    pet, presenter, reader, wait_open, tick = flight
    window = pet.window
    _start_flight_wander(pet, "travel")
    wait_open("moveRight")
    tick(-1)
    _assert_opening(pet, "landRight")
    worker = window._video
    displayed = worker.index
    assert pet.catalog.video_cell("moveRight", 4) == (worker.video, displayed)
    retry = Mock(wraps=window.video_pose)
    monkeypatch.setattr(window, "video_pose", retry)
    window._video_ready.emit(worker)  # Earlier cell's queued notification, landing still blocked.
    qtbot.waitUntil(lambda: retry.called)
    assert retry.call_args.args[:2] == ("landRight", 0)
    assert window._video_pose_target is None
    window._video_pose_target = window._video_opening_target  # Also exercise defensive cancellation.
    pet._cancel_playback_preload(resume_pacing=False, superseded=True)
    assert window._video is worker and window._video_pose_target is None
    wake = Mock()
    window.video_frame_available.connect(wake)
    target = worker.target
    reader.can_read.set()
    qtbot.waitUntil(lambda: worker.has_ready(target))
    draws = len(presenter.draws)
    window._present_current_frame()
    assert len(presenter.draws) == draws + 1 and presenter.draws[-1][0] == displayed
    assert worker.target == displayed and not window.video_pending
    assert window.frame_presented and window.video_hw_active
    QGuiApplication.processEvents()
    wake.assert_not_called()


def test_flight_sortie_reopens_same_mp4_at_zero_then_lands(flight, qtbot):
    pet, _, reader, wait_open, tick = flight
    assert pet.trigger_sequence("flightSortie")
    wait_open("moveRight")
    worker = pet.window._video
    for action in ("moveRight", "landRight"):
        tick()
        assert pet.window.current_frame.identity[1:4:2] == ("moveRight", 4)
        _assert_opening(pet, action)
        reader.can_read.set()
        wait_open(action)
        assert pet.window._video is worker and reader.opened == 1
    tick()
    reader.can_read.set()
    qtbot.waitUntil(lambda: pet.window.current_frame.identity[1] == "rest")
    assert not pet.multiform.busy


@pytest.mark.parametrize("surface", ["valid", "missing", "resized", "breaker"])
def test_takeoff_handoff_holds_only_a_valid_gpu_surface(flight, monkeypatch, surface):
    pet, presenter, reader, wait_open, tick = flight
    window = pet.window
    _start_flight_wander(pet, "takeoff")
    wait_open("takeoffRight")
    displayed_hit = window._video_hit
    if surface == "missing":
        presenter.video_active = False
    elif surface == "resized":
        window._dcomp_presented_key = (*window._dcomp_presented_key[:-1], window.height() + 1)
    scale = Mock(wraps=window._scaled_surface)
    monkeypatch.setattr(window, "_scaled_surface", scale)
    monkeypatch.setattr(presenter, "sync_geometry", Mock())
    invalidations = []
    window.input_geometry_changed.connect(lambda _: invalidations.append((window.surface_serial, window._video_hit)))
    serial = window.surface_serial
    tick()
    assert window.current_frame.identity[1:4:2] == ("takeoffRight", 3)
    _assert_opening(pet, "moveRight")
    if surface in {"valid", "breaker"}:
        scale.assert_not_called()
        presenter.sync_geometry.assert_called_with(visible=True)
        assert window.video_hw_active and not window.frame_presented
        assert window._video_hit == displayed_hit
        assert window.surface_serial == serial + 2  # Outgoing pose, then restored GPU mask.
        assert (window.surface_serial, displayed_hit) in invalidations
        if surface == "valid":
            reader.can_read.set()
            wait_open("moveRight")
            scale.assert_not_called()
        DEFAULT_VIDEO_BREAKER.record_failure("av1", "lost device")
        window._poll_dcomp_state()
        assert not pet._pending_video_opening() and window._video_opening_target is None
    scale.assert_called_once()
    assert presenter.webps and window.frame_presented and not window._scaled_image.isNull()


def test_manual_completion_does_not_switch_back_from_pending_idle(flight, qtbot, monkeypatch):
    pet, _, reader, wait_open, tick = flight
    pet.trigger_action("moveRight")
    wait_open("moveRight")
    worker = pet.window._video
    switch = Mock(wraps=worker.switch)
    monkeypatch.setattr(worker, "switch", switch)
    tick()
    assert pet.timeline.action == "rest" and pet._pending_transaction is None
    assert pet.window.current_frame.identity[1:4:2] == ("moveRight", 4)
    assert (worker.video, worker.target) == pet.catalog.video_cell("rest", 0)
    assert pet.window.video_hw_active and pet.window._scaled_image.isNull()
    reader.can_read.set()
    qtbot.waitUntil(lambda: pet.window.current_frame.identity[1:4:2] == ("rest", 0))
    switch.assert_called_once()
    assert pet.window.video_hw_active and pet.animation_timer.isActive()


def test_video_opening_preserves_warming_decoder_across_non_video_idle_ticks(playback, qtbot, monkeypatch):
    pet, presenter, controller = playback
    window, catalog = pet.window, pet.catalog
    window._dcomp = presenter
    controller.can_read.clear()
    monkeypatch.setattr(
        "shiyi_desktop_pet.hardware_capabilities.can_use_hardware_video",
        lambda *_a, **_kw: True,
    )
    assert window.can_use_video_opening("rest", 0) is True
    claimed, ready_pose = window.prepare_video_opening("rest", 0, "full")
    assert claimed is True and ready_pose is None
    assert window.is_video_opening_in_flight("rest", 0) is True
    warming = window._video
    assert warming is not None

    # Presenting a non-video outgoing idle frame must NOT tear down the warming video decoder!
    monkeypatch.setattr(window, "_video_source", lambda _frame: None)
    assert window._present_video(catalog.rendered_frame("rest", 0)) is False
    assert window._video is warming

    # Cancelling the pending opening releases the warming decoder cleanly.
    controller.can_read.set()
    window.cancel_video_opening()
    assert window._video is None
    assert window.is_video_opening_in_flight("rest", 0) is False


def test_video_to_video_switch_reuses_worker_without_webp_fallback_or_anchor_jump(playback, qtbot, tmp_path, monkeypatch):
    pet, presenter, calls = playback
    window, catalog = pet.window, pet.catalog
    window._dcomp = presenter
    monkeypatch.setattr(
        "shiyi_desktop_pet.hardware_capabilities.can_use_hardware_video",
        lambda *_a, **_kw: True,
    )
    # Give walkLeft its own distinct VideoAtlasDefinition (simulating idle main.mp4 -> moveLeft main7.mp4).
    alt_mp4 = tmp_path / "alt_move.mp4"
    alt_mask = tmp_path / "alt_move.bin"
    alt_mp4.write_bytes(b"fixture-alt")
    alt_mask.write_bytes(CompactHitmask.encode_frames([b"\x80"] * 32, 2, 1))
    alt_video = VideoAtlasDefinition(alt_mp4, "av1", frame_count=32, hitmask_path=alt_mask)

    orig_video_cell = catalog.video_cell

    def routed_video_cell(action, index):
        res = orig_video_cell(action, index)
        if res is None:
            return None
        if action == "walkLeft":
            return alt_video, index
        return res

    monkeypatch.setattr(catalog, "video_cell", routed_video_cell)

    # Start idle on GPU video.
    window.set_frame(catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(lambda: window.video_hw_active)
    anchor_before = window.global_anchor()
    worker = window._video
    assert worker is not None

    # Switch directly from idle GPU video to mirrored walkLeft GPU video on a different MP4.
    claimed, pose = window.prepare_video_opening("walkLeft", 0, "full")
    assert claimed is True
    assert window._video is worker  # Reuses live persistent worker (no _retiring_video rejection!).
    assert window._retiring_video is None
    qtbot.waitUntil(lambda: window.video_pose("walkLeft", 0, "full") is not None)
    pose0 = window.video_pose("walkLeft", 0, "full")
    assert pose0 is not None and pose0.image.isNull()
    webp_before = len(presenter.webps)
    window.set_frame(pose0, 100)
    assert window.video_hw_active
    assert len(presenter.webps) == webp_before  # Zero WebP fallback!
    assert presenter.draws[-1][2]["mirror"] is True
    assert window.global_anchor() == anchor_before

    # Advance next frame on GPU-only fast path without WebP or layout churn.
    qtbot.waitUntil(lambda: window.video_pose("walkLeft", 1, "full") is not None)
    pose1 = window.video_pose("walkLeft", 1, "full")
    assert pose1 is not None and pose1.image.isNull()
    window.set_frame(pose1, 100)
    assert window.video_hw_active and window.global_anchor() == anchor_before
    assert presenter.draws[-1][0] == 1 and presenter.draws[-1][2]["mirror"] is True
    assert len(presenter.webps) == webp_before
    assert calls.opened == 2 and calls.closed == 1


@pytest.fixture
def wide_handoff(playback, qtbot, tmp_path, monkeypatch):
    pet, presenter, calls = playback
    window, catalog = pet.window, pet.catalog
    window._dcomp = presenter
    monkeypatch.setattr("shiyi_desktop_pet.hardware_capabilities.can_use_hardware_video", lambda *a, **kw: True)
    action = catalog.definition("hello")
    spec = replace(action.spec, frame_ms=16, loops=1)
    monkeypatch.setitem(catalog._action_map, "hello", replace(action, spec=spec))
    monkeypatch.setattr(catalog, "is_wide_action", lambda name: name == "hello")
    mp4, mask = tmp_path / "wide.mp4", tmp_path / "wide.bin"
    mp4.write_bytes(b"fixture-wide")
    mask.write_bytes(CompactHitmask.encode_frames([b"\x40"] * 4, 2, 1))
    wide = VideoAtlasDefinition(mp4, "av1", frame_count=4, hitmask_path=mask)
    video_cell = catalog.video_cell
    monkeypatch.setattr(catalog, "video_cell", lambda a, i: (wide, i) if a == "hello" else video_cell(a, i))
    window.set_frame(catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(lambda: window.video_hw_active and window._video.has_ready(2))
    return pet, presenter, calls, window._video, wide


@pytest.mark.parametrize("cover", ["video", "webp"])
@pytest.mark.parametrize("mismatch", ["none", "retired", "spec", "mask", "incomplete", "video"])
def test_cached_idle_can_open_before_the_decoder_returns_only_with_the_exact_sheet(
    wide_handoff, qtbot, monkeypatch, mismatch, cover,
):
    from shiyi_desktop_pet._dcomp_idle import IdleAtlas, IdleClock

    pet, presenter, calls, worker, wide = wide_handoff
    window, catalog = pet.window, pet.catalog
    action = catalog.definition("rest")
    spec = replace(action.spec, frame_count=24, frame_ms=17, frame_durations=None)
    monkeypatch.setitem(catalog._action_map, "rest", replace(action, spec=spec))
    clock = IdleClock(0, 1, 0, 0)
    presenter.can_play_idle = lambda pose: atlas.complete and IdleAtlas.matches(atlas, pose)
    presenter.play_idle = Mock(return_value=True)
    pose = window._prepare_idle_pose("rest", 0, "full", clock)
    assert pose is not None
    atlas = SimpleNamespace(
        motion={}, key=pose.key, video=replace(pose.video) if mismatch == "video" else pose.video,
        spec=replace(spec) if mismatch == "spec" else spec, active=False, retired=mismatch == "retired",
        complete=mismatch != "incomplete", mask=None if mismatch == "mask" else pose.mask,
    )
    presenter._idle_atlas = atlas
    assert window.prepare_video_opening("hello", 0, "full")[0]
    qtbot.waitUntil(lambda: worker.video == wide and worker.has_ready(0))
    window.set_frame(window.video_pose("hello", 0, "full", consume_opening=True), 100)
    calls.can_read.clear()
    if cover == "webp":
        # The live decoder missed a frame and the presenter used a strip.
        # The completed idle surface still owns its pixels and hit mask.
        presenter.present(catalog.rendered_frame("hello", 1).image, mirrored=False)
        assert not window.video_hw_active
    claimed, frame = window.prepare_video_opening("rest", 0, "full")
    assert claimed and worker.video is pose.video
    if mismatch != "none":
        assert frame is None and window.is_video_opening_in_flight("rest")
        presenter.play_idle.assert_not_called()
        return
    assert frame is not None and frame.image.isNull() and window._video_opening_target is None
    window.set_frame(frame, 100)
    assert presenter.play_idle.call_args.args[0].clock is None
    assert window._presented_video_hit == (pose.mask, pose.first)
    next_frame = window.video_pose("rest", 1, "full", idle_clock=clock)
    assert next_frame is not None
    window.set_frame(next_frame, 100)
    assert presenter.play_idle.call_args.args[0].clock is clock
    assert window._presented_video_hit == (pose.mask, pose.first + 1)
    calls.can_read.set()
    qtbot.waitUntil(lambda: worker.has_ready(worker.target))
    assert window.video_pose("rest", 2, "full", idle_clock=clock) is not None
    assert worker.index == worker.target and worker.buffered is None


@pytest.mark.parametrize("cancel", [False, True])
def test_wide_opening_plays_only_exact_buffered_idle_poses(wide_handoff, qtbot, monkeypatch, cancel):
    pet, presenter, calls, worker, wide = wide_handoff
    window = pet.window
    mask = worker.mask
    calls.can_read.clear()
    assert window.prepare_video_opening("hello", 0, "full") == (True, None)
    assert window.has_buffered_video("rest")
    assert window.buffered_video_pose("rest", 0, "full") is None
    assert window.buffered_video_pose("walkRight", 1, "full") is None
    releases = []
    for sample in worker.buffered.frames.values():
        sample.release = Mock(wraps=sample.release)
        releases.append(sample.release)
    webps = len(presenter.webps)
    monkeypatch.setattr(pet, "_pending_video_opening", lambda: True)
    monkeypatch.setattr(pet, "_show_cached_pose", lambda *a: pytest.fail("GPU handoff wrapped to a WebP prefix"))
    pet._outgoing_idle = "rest", 0, 180
    for i in (1, 2):
        pet._render_pending_idle(180 * i)
        assert window.current_frame.identity[1:4:2] == ("rest", i)
        assert presenter.draws[-1][0] == i
        assert window._presented_video_hit == (mask, i)
        assert window._video_opening_target == (wide, 0)
        assert window._video is worker and worker.video == wide and worker.target == 0
    pet._render_pending_idle(540)
    assert window.current_frame.identity[3] == 2 and len(presenter.webps) == webps
    assert not any(release.called for release in releases)
    if cancel:
        window.cancel_video_opening()
        assert window._video is None
        calls.can_read.set()
        qtbot.waitUntil(lambda: worker.finished)
    else:
        calls.can_read.set()
        qtbot.waitUntil(lambda: worker.has_ready(0))
        pose = window.video_pose("hello", 0, "full", consume_opening=True)
        assert pose is not None
        window.set_frame(pose, 100)
        assert window._presented_video_hit == (worker.mask, 0) and worker.mask is not mask
    assert worker.buffered is None and releases
    assert all(release.call_count == 1 for release in releases)


@pytest.mark.parametrize("speed, first", [("normal", 180), ("fast", 135), ("slow", 225)])
def test_pending_idle_follows_the_live_speed_and_changes(wide_handoff, monkeypatch, speed, first):
    pet, presenter, calls, worker, wide = wide_handoff
    calls.can_read.clear()
    assert pet.window.prepare_video_opening("hello", 0, "full") == (True, None)
    monkeypatch.setattr(pet, "_pending_video_opening", lambda: True)
    pet.host._settings = replace(pet._settings, animation_speed=speed)
    pet._playback.start("rest", 1000)
    pet._outgoing_idle = "rest", 1000, 180
    assert pet._pending_idle_delay(1000) == first
    pet._render_pending_idle(1000 + first - 1)
    assert presenter.draws[-1][0] == 0
    pet._render_pending_idle(1000 + first)
    assert presenter.draws[-1][0] == 1
    pet.host._settings = replace(pet._settings, animation_speed="normal")
    pet._playback.speed_changed(pet, speed, 1000 + first)
    assert pet._pending_idle_delay(1000 + first) == 180
    pet._render_pending_idle(1000 + first + 180)
    assert presenter.draws[-1][0] == 2 and worker.video == wide and worker.target == 0


@pytest.mark.parametrize("speed, samples", [("normal", 8), ("fast", 11), ("slow", 0)])
def test_wide_window_tracks_speed_only_during_manual_playback(wide_handoff, monkeypatch, speed, samples):
    pet, _, _, worker, _ = wide_handoff
    pet.host._settings = replace(pet._settings, animation_speed=speed)
    monkeypatch.setattr(pet.behavior, "mode", BehaviorMode.MANUAL_ACTION)
    monkeypatch.setattr(pet, "_in_playback_tick", True)
    monkeypatch.setattr(pet, "_show_frame", Mock())
    monkeypatch.setattr(pet.window, "prepare_idle_return", Mock())
    video_pose = Mock()
    monkeypatch.setattr(pet.window, "video_pose", video_pose)
    assert pet._show_action_frame("hello", 1)
    assert video_pose.call_args.kwargs["wide_window"] == samples
    monkeypatch.setattr(pet, "_preview_scale_percent", 125)
    assert pet._show_action_frame("hello", 1)
    assert video_pose.call_args.kwargs["wide_window"] == 0

    # A shared atlas can have an unrelated clip immediately after this one.
    action = pet.catalog.definition("hello")
    spec = replace(action.spec, frame_count=32)
    monkeypatch.setitem(pet.catalog._action_map, "hello", replace(action, spec=spec))
    request = Mock(return_value=False)
    monkeypatch.setattr(worker, "request", request)
    for index in (3, 29):
        assert not pet.window._claim_video("hello", index, 80 + index, wide_window=samples)
        stop = min(80 + index + samples, 112) if samples else None
        request.assert_called_with(80 + index, loop=None, wide_end=stop)


def test_wide_recovery_requires_matching_gpu_runway(wide_handoff, qtbot):
    pet, presenter, calls, worker, wide = wide_handoff
    window = pet.window
    assert window.prepare_video_opening("hello", 0, "full")[0]
    qtbot.waitUntil(lambda: worker.has_ready(3))
    pose = window.video_pose("hello", 0, "full", consume_opening=True, wide_window=11)
    window.set_frame(pose, 100)
    assert worker._wide_end == 4
    assert window.video_caught_up("hello", 0)
    assert not window.video_caught_up("rest", 0)
    assert not window.video_caught_up("hello", 1)
    window.set_frame(window.video_pose("hello", 1, "full"), 100)
    assert worker._wide_end is None
    assert window.video_caught_up("hello", 1)
    window.set_frame(window.video_pose("hello", 2, "full"), 100)
    assert worker.has_ready(3) and not window.video_caught_up("hello", 2)


def test_retire_only_recovered_wide_refill_and_allow_future_fallback(wide_handoff, monkeypatch):
    pet, presenter, calls, worker, wide = wide_handoff
    caught_up = Mock(return_value=False)
    cancel, release = Mock(), Mock()
    monkeypatch.setattr(pet.window, "video_caught_up", caught_up)
    monkeypatch.setattr(pet._preloader, "cancel_strip_work", cancel)
    monkeypatch.setattr(pet._preloader.surface_cache, "release_stream_plan", release)
    pet._strip_playhead = pet._playback_token, "hello", 0
    pet._strip_coverage = pet._refill_pending = ("previous",)
    pet._strip_refill = Mock()
    pet._retire_wide_fallback("hello", 1)
    pet._retire_wide_fallback("rest", 2)
    caught_up.assert_not_called()
    pet._retire_wide_fallback("hello", 2)
    caught_up.return_value = True
    pet._opening_runway = object()
    pet._retire_wide_fallback("hello", 2)
    cancel.assert_not_called()
    release.assert_not_called()
    pet._opening_runway = None
    pet._retire_wide_fallback("hello", 2)
    pet._retire_wide_fallback("hello", 3)
    cancel.assert_called_once_with()
    release.assert_called_once_with(pet._strip_plan)
    assert pet._strip_playhead is pet._strip_coverage is pet._refill_pending is pet._strip_refill is None


def test_manual_video_keeps_the_exact_tail_while_reopening_idle(wide_handoff, qtbot, monkeypatch):
    pet, presenter, calls, worker, _ = wide_handoff
    window = pet.window
    idle = worker.video
    monkeypatch.setattr(pet.catalog, "is_wide_action", lambda name: False)
    monkeypatch.setattr(pet.behavior, "mode", BehaviorMode.MANUAL_ACTION)
    monkeypatch.setattr(pet, "_in_playback_tick", True)
    assert window.prepare_video_opening("hello", 0, "full")[0]
    qtbot.waitUntil(lambda: worker.has_ready(3))
    window.set_frame(window.video_pose("hello", 0, "full", consume_opening=True), 100)
    old_mask = worker.mask
    calls.can_read.clear()
    try:
        # A loop or a preview must not trigger the handoff.
        assert pet._show_action_frame("hello", 1, loop=True)
        assert worker.buffered is None and worker.video != idle
        with monkeypatch.context() as patch:
            patch.setattr(pet, "_preview_scale_percent", 100)
            assert pet._show_action_frame("hello", 1, loop=False)
            assert worker.buffered is None and worker.video != idle
        for index in (2, 3):
            assert pet._show_action_frame("hello", index, loop=False)
            assert worker.video == idle and worker.target == 0
            assert presenter.draws[-1][0] == index
            assert window._presented_video_hit == (old_mask, index)
    finally:
        calls.can_read.set()
    qtbot.waitUntil(lambda: worker.has_ready(0))
    assert pet._show_action_frame("rest", 0, loop=True)
    assert worker.buffered is None and worker.index == 0
    assert window._presented_video_hit == (worker.mask, 0)


def test_early_idle_decode_never_steals_an_incomplete_action_tail(wide_handoff, qtbot):
    pet, presenter, calls, worker, wide = wide_handoff
    window = pet.window
    idle = worker.video
    # Cell 3 is not in the three-cell idle loop. A failed reservation is atomic.
    assert not worker.switch(wide, 0, "auto", window._render_session, outgoing="rest", required=(1, 3))
    assert worker.video == idle and worker.index == 0 and worker.has_ready(1) and worker.has_ready(2)
    assert worker.buffered is None
    assert window.prepare_video_opening("hello", 0, "full")[0]
    qtbot.waitUntil(lambda: worker.has_ready(3))
    window.set_frame(window.video_pose("hello", 0, "full", consume_opening=True), 100)
    old_mask = worker.mask
    calls.can_read.clear()
    window.prepare_idle_return("hello", 1, "rest")
    assert worker.video == idle and worker.index == -1 and set(worker.buffered.frames) == {1, 2, 3}
    webps = len(presenter.webps)
    for i in (1, 2, 3):
        frame = window.video_pose("hello", i, "full")
        assert frame is not None
        window.set_frame(frame, 100)
        assert presenter.draws[-1][0] == i
        assert window._presented_video_hit == (old_mask, i)
        assert worker.video == idle and worker.target == 0
    presenter.device_generation = 1
    assert window.buffered_video_pose("hello", 3, "full") is None
    presenter.device_generation = 0
    calls.can_read.set()
    qtbot.waitUntil(lambda: worker.has_ready(0))
    window.set_frame(window.video_pose("rest", 0, "full"), 100)
    assert worker.index == 0 and worker.buffered is None and window._video is worker
    assert window._presented_video_hit == (worker.mask, 0) and len(presenter.webps) == webps
    assert calls.opened == 3 and calls.closed == 2


@pytest.mark.parametrize("cached", [False, True])
@pytest.mark.parametrize("preempted", [False, True])
def test_late_wide_return_uses_only_the_matching_cached_idle_pose(
    wide_handoff, qtbot, monkeypatch, cached, preempted,
):
    pet, presenter, calls, worker, wide = wide_handoff
    window, catalog = pet.window, pet.catalog
    assert window.prepare_video_opening("hello", 0, "full")[0]
    qtbot.waitUntil(lambda: worker.has_ready(3))
    window.set_frame(window.video_pose("hello", 0, "full", consume_opening=True), 100)
    calls.can_read.clear()
    if preempted:
        window.prepare_idle_return("hello", 1, "rest")
    assert pet._show_action_frame("hello", 3)
    final_mask = window._presented_video_hit
    assert worker.index == (-1 if preempted else 3) and final_mask[1] == 3
    assert not window.can_show_cached_idle("rest", "full")
    assert window.video_pose("rest", 0, "full") is None
    assert not window.can_show_cached_idle("walkRight", "full")
    assert not window.can_show_cached_idle("rest", "different")
    presenter.device_generation = 1
    assert not window.can_show_cached_idle("rest", "full")
    presenter.device_generation = 0
    assert worker.index == -1
    assert (worker.buffered is not None) == preempted
    if not preempted:
        # A replaced display key or hit target cannot vouch for the visible pose.
        for name, value in (
            ("_dcomp_presented_key", None),
            ("_presented_video_hit", None),
            ("_video_hit", None),
            ("_video_pose_target", None),
            ("_closing", True),
        ):
            with monkeypatch.context() as patch:
                patch.setattr(window, name, value)
                assert not window.can_show_cached_idle("rest", "full")
        assert window.buffered_video_pose("hello", 3, "full") is None
    ready = catalog.rendered_frame("rest", 0)
    key = (pet.pet_id, "cell", "character", 0, 0, 1000)
    monkeypatch.setattr(catalog, "strip_surface_key", lambda *args: key)
    lookup = Mock(return_value=(ready, ready.image, None) if cached else None)
    monkeypatch.setattr(pet._preloader, "cached_frame", lookup)
    monkeypatch.setattr(catalog, "rendered_frame", Mock(side_effect=AssertionError("cold read")))
    monkeypatch.setattr(pet, "_queue_strip_batches", Mock(side_effect=AssertionError("speculative decode")))
    assert pet._show_action_frame("rest", 0) is cached
    assert lookup.call_args.args[0] == key
    assert window.is_video_pending_for("rest", 0) and worker.index == -1
    if cached:
        assert window.current_frame.identity == ready.identity
        assert not window.video_hw_active and window._presented_video_hit is None
    else:
        assert window.current_frame.identity[1:4:2] == ("hello", 3)
        assert window._presented_video_hit == final_mask
    calls.can_read.set()
    qtbot.waitUntil(lambda: worker.has_ready(0))
    assert pet._show_action_frame("rest", 0)
    assert worker.buffered is None and window.video_hw_active
    assert window._presented_video_hit == (worker.mask, 0)


def test_gpu_return_only_requests_a_missing_first_row(wide_handoff, monkeypatch):
    pet, presenter, calls, worker, wide = wide_handoff
    catalog = pet.catalog
    cell = (pet.pet_id, "cell", "character", 2, 3, 1000)
    monkeypatch.setattr(catalog, "strip_surface_key", lambda *args: cell)
    monkeypatch.setattr(catalog, "row_frame_identities", lambda *args, **kwargs: (cell,))
    cached = Mock(side_effect=[True, False])
    request = Mock()
    monkeypatch.setattr(pet._preloader, "are_frames_cached", cached)
    monkeypatch.setattr(pet, "_request_strip_row", request)
    pet._prepare_idle_standby("hello", "full")
    request.assert_not_called()
    pet._prepare_idle_standby("hello", "full")
    request.assert_called_once()
    assert request.call_args.args[:4] == ("rest", "character", 2, 3)
    assert request.call_args.kwargs == {"resident": True}


@pytest.mark.parametrize("failure", ["asset", "read"])
def test_failure_of_speculative_idle_preserves_only_valid_action_tail(wide_handoff, qtbot, failure):
    pet, presenter, calls, worker, wide = wide_handoff
    window = pet.window
    assert window.prepare_video_opening("hello", 0, "full")[0]
    qtbot.waitUntil(lambda: worker.has_ready(3))
    window.set_frame(window.video_pose("hello", 0, "full", consume_opening=True), 100)
    calls.can_read.clear()
    calls.error = failure
    window.prepare_idle_return("hello", 1, "rest")
    window.set_frame(window.video_pose("hello", 1, "full"), 100)
    calls.can_read.set()
    qtbot.waitUntil(lambda: worker.finished)
    window._on_video_ready(worker)
    if failure == "read":
        assert DEFAULT_VIDEO_BREAKER.is_tripped(wide.codec)
        assert window._video is None and worker.buffered is None
        return
    assert worker.buffered is not None and worker.buffered.video == wide
    assert window._video is worker and worker.finished
    for index in (2, 3):
        window.set_frame(window.video_pose("hello", index, "full"), 100)
        assert presenter.draws[-1][0] == index
    assert window.video_pose("rest", 0, "full") is None
    assert worker.buffered is None and window._video is None


def test_present_video_frame_sets_transform_and_geometry_before_present(monkeypatch):
    from shiyi_desktop_pet import _dcomp_presenter as mod

    events = []
    presenter = object.__new__(mod.DCompPresenter)
    presenter._closed = False
    presenter._visual_hwnd = 1
    presenter._video_support_enabled = True
    presenter._video_shader_failed = False
    presenter._video_active = False
    presenter._visible = True
    presenter._geometry_dirty = True
    presenter._last_rect = (100, 100, 300, 400)
    presenter._sc_size = (300, 400)
    presenter._last_matrix = (-1.0, 0.0, 0.0, 1.0, 300.0, 0.0)  # Previous mirrored WebP transform!
    presenter._swapchain = ctypes.c_void_p(111)
    presenter._dcomp_visual = ctypes.c_void_p(222)
    presenter._dcomp_dev = ctypes.c_void_p(333)
    presenter._multithread = ctypes.c_void_p(444)
    presenter._dev = ctypes.c_void_p(555)
    presenter._ctx = ctypes.c_void_p(666)
    presenter._video_shader = SimpleNamespace(
        render=lambda *_a, **_kw: events.append("shader_render"),
    )
    presenter._drain_retired_visuals = lambda: None
    presenter._ensure_swapchain = lambda w, h: False
    presenter._get_backbuffer = lambda _sc: ctypes.c_void_p(777)
    presenter._sync_geometry_rect = lambda rect: (events.append(("sync_geometry", rect)), True)[1]

    def fake_com_call(ptr, slot, restype, argtypes, *args):
        if ptr is presenter._dcomp_visual and slot == 8:
            events.append("set_transform")
            return 0
        if ptr is presenter._swapchain and slot == 8:
            events.append("present")
            return 0
        if ptr is presenter._dcomp_dev and slot == 3:
            events.append("commit")
            return 0
        return 0

    monkeypatch.setattr(mod, "_com_call", fake_com_call)
    monkeypatch.setattr(mod, "_com_release", lambda _p: None)

    # First frame transitions from mirrored WebP (-1.0) to HLSL-mirrored video (+1.0) with moved rect:
    ok = presenter.present_video_frame(
        ctypes.c_void_p(999), 0, content_w=300, content_h=400, dst_w=300, dst_h=400,
        mirror=True, geometry_rect=(98, 100, 300, 400),
    )
    assert ok is True
    assert events == ["set_transform", "shader_render", ("sync_geometry", (98, 100, 300, 400)), "present", "commit"]

    # Steady frame with same matrix and same rect must skip SetTransform, sync_geometry, and Commit!
    events.clear()
    presenter._last_rect = (98, 100, 300, 400)
    presenter._geometry_dirty = False
    ok2 = presenter.present_video_frame(
        ctypes.c_void_p(999), 0, content_w=300, content_h=400, dst_w=300, dst_h=400,
        mirror=True, geometry_rect=(98, 100, 300, 400),
    )
    assert ok2 is True
    assert events == ["shader_render", "present"]


def test_video_switch_never_returns_stale_atlas_cell_and_checks_exact_pending_target(playback, qtbot):
    from shiyi_desktop_pet import _video_playback as vp_mod

    pet, presenter, calls = playback
    window = pet.window
    window._dcomp = presenter

    # Decode atlas A (rest, cell 0) until ready
    window.set_frame(pet.catalog.rendered_frame("rest", 0), 100)
    qtbot.waitUntil(lambda: window.video_hw_active)
    pb = window._video
    assert pb is not None and pb.has_ready(0)
    atlas_a = pb.video
    atlas_b = replace(atlas_a, path=atlas_a.path.with_name("alt_video.mp4"))

    # Block worker reads so atlas B cannot finish decoding yet; switch to atlas B at cell 0.
    calls.can_read.clear()
    assert pb.switch(atlas_b, 0, "auto", window._render_session) is True
    # V01: Old atlas A's cell 0 MUST NOT satisfy atlas B's cell 0 request!
    assert not pb.has_ready(0)
    assert not pb.request(0)
    # V04: Pending check must only match the exact (video, target) pair, not unrelated actions.
    assert not window.is_video_pending_for("rest", 0)
    calls.can_read.set()
    window.release_video()
    qtbot.waitUntil(lambda: pb.finished)


def test_dcomp_failed_video_present_preserves_commit_pending_and_resets_matrix(monkeypatch):
    import ctypes
    from shiyi_desktop_pet import _dcomp_presenter as mod

    presenter = object.__new__(mod.DCompPresenter)
    presenter._closed = False
    presenter._visual_hwnd = 1
    presenter._video_support_enabled = True
    presenter._video_shader_failed = False
    presenter._video_active = False
    presenter._visible = True
    presenter._geometry_dirty = False
    presenter._commit_pending = False
    presenter._last_rect = (0, 0, 100, 100)
    presenter._sc_size = (100, 100)
    presenter._last_matrix = (-1.0, 0.0, 0.0, 1.0, 100.0, 0.0)
    presenter._swapchain = ctypes.c_void_p(111)
    presenter._dcomp_visual = ctypes.c_void_p(222)
    presenter._dcomp_dev = ctypes.c_void_p(333)
    presenter._multithread = ctypes.c_void_p(444)
    presenter._dev = ctypes.c_void_p(555)
    presenter._ctx = ctypes.c_void_p(666)
    presenter._video_shader = SimpleNamespace(
        render=lambda *_a, **_kw: (_ for _ in ()).throw(RuntimeError("shader fault")),
    )
    presenter._drain_retired_visuals = lambda: None
    presenter._ensure_swapchain = lambda w, h: False
    presenter._get_backbuffer = lambda _sc: ctypes.c_void_p(777)

    monkeypatch.setattr(mod, "_com_call", lambda *a, **kw: 0)
    monkeypatch.setattr(mod, "_com_release", lambda _p: None)

    ok = presenter.present_video_frame(
        ctypes.c_void_p(999), 0, content_w=100, content_h=100, dst_w=100, dst_h=100, mirror=False,
    )
    assert ok is False
    assert presenter._commit_pending is True
    assert presenter._last_matrix is None


@pytest.mark.parametrize("condition", [
    "ready", "pending", "cancel", "mode", "shutdown", "codec", "mask", "generation",
    "wrong_cell", "unconfirmed", "wide", "unprimed", "replacement",
])
def test_click_video_keeps_the_foreground_reader_until_an_exact_claim(
    wide_handoff, monkeypatch, qtbot, condition,
):
    pet, presenter, calls, live, clip = wide_handoff
    win = pet.window
    original_hit, original_frame = win._presented_video_hit, win.current_frame
    monkeypatch.setattr(pet.catalog, "is_wide_action", lambda action: condition == "wide")
    presenter._idle_atlas = SimpleNamespace(
        video=live.video, active=True, complete=condition != "unprimed", retired=False, mask=live.mask,
    )
    monkeypatch.setattr(type(win), "body_click_pending", property(lambda self: True))
    if condition == "pending":
        calls.can_read.clear()
    elif condition == "codec":
        calls.error = "open"
    win.warm_click_video("hello")
    pending = win._click_video
    if condition in ("wide", "unprimed"):
        assert pending is None and win._video is live
        return
    assert pending and pending.video is clip and pending is not live
    win.warm_click_video("hello")
    assert win._click_video is pending
    if condition == "codec":
        qtbot.waitUntil(lambda: pending.finished)
        assert not DEFAULT_VIDEO_BREAKER.is_tripped(clip.codec, device=live.device)
    elif condition != "pending":
        qtbot.waitUntil(lambda: pending.has_ready(0))
    assert win._video is live and win._presented_video_hit == original_hit
    assert win.current_frame is original_frame and win._video_opening_target is None
    if condition == "mode":
        win.set_video_decode_mode("webp_only")
        assert win._video is None and win._click_video is None
    elif condition == "shutdown":
        assert win.wait_for_video_workers()
        assert win._video is None and not win._retiring_videos
    elif condition == "cancel":
        win.click_preview_cancelled.emit()
        assert win._video is live and win._click_video is None
    else:
        win._dispatching_single_click = condition != "unconfirmed"
        if condition == "mask":
            pending.mask = None
        if condition == "generation":
            win._video_device_generation += 1
        if condition == "ready":
            claimed, frame = win.prepare_video_opening("hello", 0, "full")
            assert claimed and frame is not None and win._video is pending and pending.index == 0
            assert win._click_video is None and not pending._speculative
            win.click_preview_cancelled.emit()
            assert not pending.finished and win._video is pending
            win.set_frame(frame, 100)
            assert win._presented_video_hit == (pending.mask, 0)
            return
        win._take_click_video((replace(clip) if condition == "replacement" else clip, int(condition == "wrong_cell")))
        assert win._video is live and win._click_video is pending
        win.cancel_click_video()
    calls.can_read.set()
    qtbot.waitUntil(lambda: pending.finished)
    assert win._click_video is None


def test_decoder_roundtrip_refills_only_evicted_walk_sheets(playback, monkeypatch):
    from dataclasses import replace

    pet, _, _ = playback
    settings = replace(pet._settings, wander_enabled=True, video_decode_mode="auto")
    monkeypatch.setattr(type(pet), "_settings", property(lambda _: settings))
    monkeypatch.setattr(pet, "_started", True)
    monkeypatch.setattr(pet._preloader, "inflight_strip_bytes", lambda: 0)
    cached, built = set(), []

    def plan(*args):
        pet._walk_clips = ["walkRight", "burstRight"]
        return []

    def prepare(key, quality):
        if key not in cached:
            built.append(key)
            cached.add(key)
        return True

    monkeypatch.setattr(pet, "_idle_spares", plan)
    monkeypatch.setattr(pet.window, "reset_walk_sheets", cached.clear)
    monkeypatch.setattr(pet.window, "prepare_walk_sheet", prepare)
    for _ in range(2):
        pet._warm_walk_row()
    assert built == ["walkRight", "burstRight"]
    settings = replace(settings, video_decode_mode="webp_only")
    pet._on_video_frame_available()
    cached.remove("burstRight")
    settings = replace(settings, video_decode_mode="auto")
    for _ in range(3):
        pet._warm_walk_row()
    assert built == ["walkRight", "burstRight", "burstRight"]
    monkeypatch.setattr(pet, "_resident_budget_bytes", lambda: 36)
    pet._warm_walk_row()
    assert built[-1] == "walkRight" and cached == {"walkRight"}


@pytest.mark.parametrize("case", ["ready", "cancel", "replaced", "different_device", "no_mask", "short", "hidden"])
def test_click_preview_requires_the_exact_pending_interaction_and_preserves_idle_input(
    wide_handoff, qtbot, monkeypatch, case,
):
    pet, display, calls, live, source = wide_handoff
    win, catalog = pet.window, pet.catalog
    before = win.current_frame, win._presented_video_hit
    action = catalog.definition("hello")
    count = 120 if case == "short" else 160
    spec = replace(action.spec, frame_count=count, frame_durations=None, hold_ms=0)
    monkeypatch.setitem(catalog._action_map, "hello", replace(action, spec=spec))
    source.hitmask_path.write_bytes(CompactHitmask.encode_frames([b"\x40"] * count, 2, 1))
    clip = replace(source, frame_count=count)
    video_cell = catalog.video_cell
    monkeypatch.setattr(catalog, "video_cell", lambda a, i: (clip, i) if a == "hello" else video_cell(a, i))
    monkeypatch.setattr(catalog, "is_wide_action", lambda a: False)
    monkeypatch.setattr(type(win), "body_click_pending", property(lambda self: True))
    display._idle_atlas = SimpleNamespace(video=live.video, active=True, complete=True, retired=False)
    display.can_play_idle = Mock(return_value=False)
    display.prime_preview, display.discard_preview = Mock(), Mock()
    calls.can_read.clear()
    win.warm_click_video("hello")
    pending = win._click_video
    assert pending and pending.video is clip
    if case == "different_device":
        win._video_device_generation += 1
    elif case == "hidden":
        monkeypatch.setattr(win, "_is_media_blocked", lambda: True)
    elif case == "replaced":
        clip = replace(clip)
    elif case == "no_mask":
        monkeypatch.setattr(win, "_click_sheet_action", None)
    calls.can_read.set()
    qtbot.waitUntil(lambda: pending.has_ready(0))
    if case == "no_mask":
        pending.mask = None
        win._click_sheet_action = "hello"
    win._on_video_ready(pending)
    win._on_video_ready(pending)
    assert win._video is live and win._click_video is pending
    assert (win.current_frame, win._presented_video_hit) == before
    if case in ("ready", "cancel"):
        display.prime_preview.assert_called_once()
        pose = display.prime_preview.call_args.args[0]
        assert pose.clock is None and pose.index == 0 and pose.video is clip
        assert pose.mask is pending.mask and pose.prime.__self__ is pending
    else:
        display.prime_preview.assert_not_called()
    if case == "ready":
        win._dispatching_single_click = True
        win._take_click_video((clip, 0))
        win.cancel_click_video()
        display.discard_preview.assert_not_called()
        assert win._video is pending and win._click_video is None
    else:
        win.cancel_click_video()
        win.cancel_click_video()
        display.discard_preview.assert_called_once_with()
        assert win._video is live and win._click_video is None
        qtbot.waitUntil(lambda: pending.finished)


def test_movement_warmup_only_requests_one_uncached_row_and_respects_residency(playback, monkeypatch):
    pet, _, _ = playback
    catalog = pet.catalog
    from dataclasses import replace

    action = "walkRight"
    settings = replace(pet._settings, wander_enabled=True)
    form = pet._current_form()
    monkeypatch.setattr(type(pet), "_settings", property(lambda _: settings))
    monkeypatch.setattr(type(catalog), "form_keys", property(lambda _: (form,)))
    monkeypatch.setattr(pet, "_started", True)
    monkeypatch.setattr(catalog, "movement_actions_for", lambda *a, **kw: (catalog.definition(action),))
    monkeypatch.setattr(catalog, "allows_wander_for", lambda *_: True)
    monkeypatch.setattr(catalog, "streams_action", lambda *_: True)
    monkeypatch.setattr(catalog, "strip_surface_bytes", lambda *a, **kw: 60)
    monkeypatch.setattr(pet, "_resident_budget_bytes", lambda: 300)
    cells = {("character", i): ((pet.pet_id, "cell", "character", i, 0, 1000),) for i in range(6)}
    plans = Mock(side_effect=lambda a, q, *, row_count: dict(list(cells.items())[:row_count]))
    monkeypatch.setattr(catalog, "opening_strip_cells", plans)
    monkeypatch.setattr(pet, "_strip_row_request",
                        lambda a, atlas, row, *args, **kw: (row, None, dict(resident=kw["resident"])))
    pushed = Mock(return_value=True)
    queue = pet._preloader
    monkeypatch.setattr(queue, "request_strip_batch", pushed)
    monkeypatch.setattr(queue, "are_frames_cached", lambda keys, *a, **kw: keys == cells[("character", 0)])
    busy = Mock(return_value=12)
    monkeypatch.setattr(queue, "inflight_strip_bytes", busy)
    pet._warm_walk_row()
    busy.return_value = 0
    with monkeypatch.context() as preview:
        preview.setattr(pet, "_click_prefix", object())
        pet._warm_walk_row()
    plans.assert_not_called()
    pet._warm_walk_row()
    assert plans.call_args.kwargs["row_count"] == 3
    assert pushed.call_count == 1 and pushed.call_args.args[0] == 1
    options = pushed.call_args.kwargs
    assert options["idle_prefetch"] and options["speculative"] is not None and options["resident"]
    pet._warm_walk_row()
    pet._warm_walk_row()
    assert [c.args[0] for c in pushed.call_args_list] == [1, 2]
    monkeypatch.setattr(pet, "_resident_budget_bytes", lambda: 36)
    pet._warm_walk_row()
    assert pushed.call_count == 2 and plans.call_count == 1


@pytest.mark.parametrize("direction", ["walkRight", "walkLeft"])
def test_late_movement_uses_the_exact_cached_pose_and_never_an_adjacent_one(playback, monkeypatch, direction):
    pet, _, _ = playback
    window, catalog = pet.window, pet.catalog
    monkeypatch.setattr(pet, "_started", True)
    monkeypatch.setattr(window, "video_pose", lambda *a, **kw: None)
    monkeypatch.setattr(window, "is_video_pending_for", lambda *a: True)
    monkeypatch.setattr(window, "can_show_cached_idle", lambda *a: True)
    cell = (pet.pet_id, "cell", "character", 1, 3, 1000)
    monkeypatch.setattr(catalog, "strip_surface_key", lambda a, i, q: cell if i == 1 else None)
    show = Mock()
    cached = Mock(return_value=object())
    monkeypatch.setattr(pet, "_show_ready_strip", show)
    monkeypatch.setattr(pet._preloader, "cached_frame", cached)
    assert pet._show_action_frame(direction, 1)
    assert cached.call_args.args[0] == cell
    show.assert_called_once_with(direction, 1, pet._effects_quality(), cached.return_value)
    assert pet._stream_request is None
    assert not pet._show_action_frame(direction, 0)
    assert pet._stream_request is not None
    assert show.call_count == cached.call_count == 1


def test_spare_rows_share_a_budget_and_do_not_displace_the_active_form(playback, monkeypatch):
    from dataclasses import replace

    pet, _, _ = playback
    catalog = pet.catalog
    settings = replace(pet._settings, wander_enabled=True)
    monkeypatch.setattr(type(pet), "_settings", property(lambda _: settings))
    monkeypatch.setattr(type(catalog), "form_keys", property(lambda _: ("base", "other", "last")))
    monkeypatch.setattr(catalog, "allows_wander_for", lambda *_: True)
    monkeypatch.setattr(catalog, "movement_actions_for", lambda *a, **kw: (catalog.definition("walkRight"),))
    monkeypatch.setattr(catalog, "idle_action_for", lambda form: form + "Idle")
    monkeypatch.setattr(catalog, "bound_burst_for", lambda *_: None)
    monkeypatch.setattr(catalog, "is_wide_action", lambda *_: False)
    monkeypatch.setattr(catalog, "streams_action", lambda *_: True)
    monkeypatch.setattr(catalog, "video_cell", lambda *a: (None, 0))
    monkeypatch.setattr(catalog, "strip_surface_bytes", lambda *a, **kw: 10)
    monkeypatch.setattr(pet, "_cap_to_native", lambda _: False)
    monkeypatch.setattr(catalog, "opening_strip_cells", lambda a, q, *, row_count:
                        {(a, row): ((a,),) for row in range(8)})
    def plan():
        return [(a, i, resident) for a, _atlas, i, _cells, resident
                in pet._idle_spares("base", 100, 1.75, "full", 150)]

    assert plan() == [
        ("walkRight", 0, True), ("walkRight", 1, True),
        ("otherIdle", 0, False), ("otherIdle", 1, False), ("lastIdle", 0, False),
        *(("walkRight", row, True) for row in range(2, 8)),
    ]
    settings = replace(settings, wander_enabled=False)
    assert plan() == [("otherIdle", 0, False), ("otherIdle", 1, False), ("lastIdle", 0, False)]
    monkeypatch.setattr(catalog, "video_cell", lambda *a: None)
    assert not plan()


def test_reusing_pose_metadata_does_not_cache_the_clock_pixels_or_scale(wide_handoff, monkeypatch):
    from shiyi_desktop_pet._dcomp_idle import IdleClock

    pet, presenter, _, _, _ = wide_handoff
    window, catalog = pet.window, pet.catalog
    action = catalog.definition("rest")
    spec = replace(action.spec, frame_count=24, frame_ms=17, frame_durations=None)
    monkeypatch.setitem(catalog._action_map, "rest", replace(action, spec=spec))
    presenter.can_play_idle = lambda pose: True
    first = window._prepare_idle_pose("rest", 0, "full", IdleClock(0, 1, 0, 0))
    assert first is not None and first.frame.image.isNull() and first.frame.body_image.isNull()
    live_clock = IdleClock(2, .75, 3, 1000)
    monkeypatch.setattr(window, "_scale_percent", 50)
    again = window._prepare_idle_pose("rest", 0, "full", live_clock)
    assert again.frame is first.frame and again.clock is live_clock and again.size != first.size
    low = window._prepare_idle_pose("rest", 0, "reduced", live_clock)
    assert low.frame is not first.frame and low.frame.identity[2] == "reduced"
    window.release_video()
    assert not window._pose_frames and window._pose_source is None


@pytest.mark.parametrize("cached", [False, True])
def test_landing_starts_a_ready_idle_loop_before_another_opening_can_block_the_timer(playback, monkeypatch, cached):
    pet, presenter, _ = playback
    pet.window._dcomp = presenter
    pet._playback.start("landRight", 1000)
    pet.behavior.set_wander_enabled(True)
    pose = Mock(return_value=pet.catalog.rendered_frame("rest", 0))
    monkeypatch.setattr(pet, "_in_playback_tick", True)
    monkeypatch.setattr(pet, "_now_ms", lambda: 1200)
    monkeypatch.setattr(pet, "_show_frame", Mock())
    monkeypatch.setattr(pet.window, "video_pose", pose)
    monkeypatch.setattr(pet.window, "can_resume_idle", lambda *args: cached)
    monkeypatch.setattr(pet.window, "flush_opening_pose", Mock())
    pet._playback._show_wander_idle(pet, 1199)
    pet.window.flush_opening_pose.assert_called_once_with()
    assert pet.timeline.action == "rest" and pet.timeline.started_ms == 1200
    clock = pose.call_args.kwargs["idle_clock"]
    if cached:
        assert clock is not None and clock is pet._playback.idle_clock(pet)
        assert clock.origin_ms == 1200
    else:
        assert clock is None

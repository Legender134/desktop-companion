"""Regression tests for Track B startup, manifest I/O, pacing, gaze, bubble, and wander optimizations."""

from __future__ import annotations

from dataclasses import replace
import json
from pathlib import Path
import stat
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtGui import QColor, QGuiApplication, QImage
from PySide6.QtWidgets import QWidget

from app_support import _controller, _dynamic_catalog
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet import _animation_atlas, pet_registry
from shiyi_desktop_pet.animation_player import AnimationTimeline
from shiyi_desktop_pet.behavior import BehaviorEngine
from shiyi_desktop_pet.geometry import Point, Rect, Size
from shiyi_desktop_pet.models import ActionRole, AnimationSpec, PetActionDefinition
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.playback_coordinator import PlaybackCoordinator, PlaybackOwner
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.speech_bubble import SpeechBubbleWindow
from shiyi_desktop_pet.wander import WanderPlanner, WanderTarget
from shiyi_desktop_pet.wander_motion import WanderMotion


def _write_strip_pack(root: Path, pet_id: str, *, strip_count: int = 4, pixel_ratio: float = 2.0) -> Path:
    pack = root / pet_id
    pack.mkdir(parents=True, exist_ok=True)
    strips = [f"sheet_r{idx:02d}.webp" for idx in range(strip_count)]
    for idx, name in enumerate(strips):
        img = QImage(16, 8, QImage.Format.Format_RGBA8888)
        img.fill(QColor(40 + idx * 30, 120, 200, 255))
        img.setPixelColor(15, 0, QColor(0, 0, 0, 0))
        assert img.save(str(pack / name), "WEBP", 100)
    manifest = {
        "spriteVersionNumber": 4,
        "id": pet_id,
        "displayName": pet_id.title(),
        "description": "Strip test pack",
        "pixelRatio": pixel_ratio,
        "iconFrame": {"atlas": "main", "row": 0, "column": 0},
        "defaultForm": "default",
        "atlases": {
            "main": {
                "path": strips[0],
                "cellWidth": 8,
                "cellHeight": 8,
                "rowStrips": strips,
            }
        },
        "actions": {
            "idle": {
                "label": "Idle",
                "role": "idle",
                "frameCount": strip_count * 2,
                "frameMs": 16,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
            },
            "moveRight": {
                "label": "Right",
                "role": "move",
                "direction": "right",
                "frameCount": 2,
                "frameMs": 16,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
            },
            "moveLeft": {
                "label": "Left",
                "role": "move",
                "direction": "left",
                "mirrorOf": "moveRight",
                "frameCount": 2,
                "frameMs": 16,
                "loop": True,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
            },
            "wave": {
                "label": "Wave",
                "role": "interaction",
                "frameCount": 2,
                "frameMs": 16,
                "loop": False,
                "layers": [{"atlas": "main", "row": 0, "startColumn": 0, "anchorX": 4, "anchorY": 8, "hitTest": True}],
            },
        },
        "forms": {
            "default": {
                "label": "Default",
                "idleAction": "idle",
                "moveRightAction": "moveRight",
                "moveLeftAction": "moveLeft",
                "representativeAction": "idle",
                "interactionActions": ["wave"],
            }
        },
    }
    (pack / "pet.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")
    return pack


def test_registry_deduplicates_same_overlay_manifest_and_preserves_real_duplicate_issue(
    tmp_path: Path, monkeypatch
):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    uhd = tmp_path / "uhd"
    cache = tmp_path / "previews"
    _write_strip_pack(bundled, "songyu", strip_count=3, pixel_ratio=1.0)
    _write_strip_pack(user, "songyu", strip_count=3, pixel_ratio=1.0)
    _write_strip_pack(uhd, "songyu", strip_count=4, pixel_ratio=3.0)
    _write_strip_pack(bundled, "peer", strip_count=2, pixel_ratio=1.0)
    _write_strip_pack(user, "peer", strip_count=2, pixel_ratio=1.0)

    inspected: list[tuple[str, Path]] = []
    orig_inspect = _animation_atlas._inspect_atlases

    def counting_inspect(definition, icon_atlas):
        inspected.append((definition.pet_id, definition.manifest_path))
        return orig_inspect(definition, icon_atlas)

    monkeypatch.setattr(pet_registry, "_inspect_atlases", counting_inspect)
    monkeypatch.setattr(_animation_atlas, "_inspect_atlases", counting_inspect)

    reg = PetRegistry(
        bundled,
        user,
        uhd_root=uhd,
        uhd_enabled_supplier=lambda: frozenset({"songyu"}),
        preview_cache_dir=cache,
    )
    snapshot, selected = reg.refresh_with_selected(("songyu",), publish=False)

    assert selected is not None and selected.pet_id == "songyu"
    assert [p.pet_id for p in snapshot.pets] == ["peer", "songyu"]
    # Each pet inspected ONCE (no duplicate inspection for user/songyu -> uhd/songyu or user/peer!)
    assert [pid for pid, _ in inspected] == ["peer", "songyu"]
    duplicate_issues = [issue.message for issue in snapshot.issues if "duplicate pet id:" in issue.message]
    assert len(duplicate_issues) == 1 and "duplicate pet id: peer" in duplicate_issues[0]

    # load_inspected_catalog reuses cached inspection without calling _inspect_atlases again
    inspected.clear()
    peer_cat = reg.load_inspected_catalog(snapshot, snapshot.by_id("peer"))
    assert peer_cat is not None and peer_cat.pet_id == "peer"
    assert inspected == []


def test_manifest_parse_atlases_uses_single_stat_per_unique_strip_and_rejects_symlinks(
    tmp_path: Path, monkeypatch
):
    pack = _write_strip_pack(tmp_path, "statPet", strip_count=4)
    strip_names = {f"sheet_r{idx:02d}.webp" for idx in range(4)}
    stat_calls: dict[str, int] = {}
    orig_stat = Path.stat

    def counting_stat(self: Path, *args, **kwargs):
        if self.parent == pack and self.name in strip_names:
            stat_calls[self.name] = stat_calls.get(self.name, 0) + 1
        return orig_stat(self, *args, **kwargs)

    monkeypatch.setattr(Path, "stat", counting_stat)
    definition = PetRegistry._load_definition(pack, is_bundled=False)
    assert len(definition.atlases[0].row_strips) == 4
    # Exactly 1 stat call per distinct strip (including strip 0 aliased with atlas.path!)
    assert stat_calls == {name: 1 for name in strip_names}

    # Symlink rejection still works via stat(follow_symlinks=False)
    target_strip = pack / "sheet_r02.webp"

    def symlink_stat(self: Path, *args, **kwargs):
        info = orig_stat(self, *args, **kwargs)
        if self == target_strip and kwargs.get("follow_symlinks") is False:
            return SimpleNamespace(st_mode=stat.S_IFLNK | 0o777, st_size=info.st_size)
        return info

    monkeypatch.setattr(Path, "stat", symlink_stat)
    with pytest.raises(ValueError, match="cannot be a link"):
        PetRegistry._load_definition(pack, is_bundled=False)


def test_wander_clip_resets_last_tick_ms_and_prefetches_travel_and_land(qapp, tmp_path: Path, monkeypatch):
    manifest = dynamic_manifest("flier")
    manifest["actions"]["takeoffRight"] = dict(
        manifest["actions"]["hello"],
        label="Takeoff",
        role="interaction",
        frameCount=2,
        frameMs=100,
        loop=False,
        repeatCount=1,
        holdMs=0,
    )
    manifest["actions"]["landRight"] = dict(
        manifest["actions"]["hello"],
        label="Land",
        role="interaction",
        frameCount=2,
        frameMs=100,
        loop=False,
        repeatCount=1,
        holdMs=0,
    )
    manifest["actions"]["walkRight"]["takeoffAction"] = "takeoffRight"
    manifest["actions"]["walkRight"]["landAction"] = "landRight"
    pack = write_manifest(tmp_path, manifest)
    write_fixture_atlases(pack, manifest)

    app, *_ = _controller(
        qapp,
        pet_registry=PetRegistry(tmp_path, None),
        settings=AppSettings(pet_id="flier", wander_enabled=True, gaze_enabled=False),
    )
    clock = [1_000]
    app._now_ms = lambda: clock[0]
    prefetched: list[str] = []
    app._prefetch_action_opening = lambda action: prefetched.append(action)

    # Intercept _start_when_ready to simulate a 500ms async decode stall before start() fires
    pending_starts: list = []
    monkeypatch.setattr(app, "_start_when_ready", lambda action, owner, start, **kw: pending_starts.append((action, start)))
    area = Rect(0, 0, 1400, 900)
    monkeypatch.setattr(app, "_current_screen_area", lambda: area)
    start_pos = Point(100.0, 200.0)
    target_pos = Point(500.0, 200.0)
    app._move_window(start_pos)
    monkeypatch.setattr(app.wander_planner, "choose_target", lambda *a, **kw: WanderTarget(target_pos, 1))
    monkeypatch.setattr(app._motion, "choose_ratio_plan", lambda *a, **kw: None)

    try:
        app._playback.last_tick_ms = 1_000
        app.begin_wander()
        assert len(pending_starts) == 1 and pending_starts[0][0] == "takeoffRight"

        # Simulate 500ms preload latency before takeoff starts
        clock[0] = 1_500
        _, start_takeoff = pending_starts.pop()
        start_takeoff()
        assert app._playback.last_tick_ms == 1_500
        # Takeoff immediately prefetches travel ("walkRight")
        assert prefetched == ["walkRight"]

        # Finish takeoff -> starts travel
        clock[0] = 1_750
        app._playback.tick(app, clock[0])
        assert len(pending_starts) == 1 and pending_starts[0][0] == "walkRight"

        # Simulate 400ms preload latency before travel starts
        clock[0] = 2_150
        _, start_travel = pending_starts.pop()
        start_travel()
        # last_tick_ms was reset to 2150 -> first tick at 2150 has delta_seconds=0 (no jump!)
        assert app._playback.last_tick_ms == 2_150
        before_pos = app._motion.position
        app._playback.tick(app, 2_150)
        assert app._motion.position == before_pos

        # Far from target -> landRight not prefetched yet
        clock[0] = 2_250
        app._playback.tick(app, clock[0])
        assert "landRight" not in prefetched

        # Approach within ~0.8s of target -> prefetches landRight ONCE
        app._motion.position = Point(target_pos.x - 50.0, target_pos.y)
        clock[0] = 2_266
        app._playback.tick(app, clock[0])
        clock[0] = 2_282
        app._playback.tick(app, clock[0])
        assert prefetched.count("landRight") == 1
    finally:
        app.shutdown()


@pytest.mark.parametrize("speed, multiplier", (("normal", 1.0), ("fast", 0.75), ("slow", 1.25)))
def test_dense_burst_paces_every_pose_and_motion_at_authored_deadlines(speed, multiplier):
    action = "burstRight"
    spec = AnimationSpec(
        row=0, frame_count=52, frame_ms=17, loops=1,
        frame_durations=tuple(18 if i % 5 == 4 else 17 for i in range(52)),
    )
    definition = PetActionDefinition(
        action, action, "Burst", 1, spec=spec, role=ActionRole.BURST_MOVE,
        direction=1, travel_start_frame=1, travel_end_frame=48,
    )
    behavior = BehaviorEngine()
    behavior.trigger_manual(action)
    playback = PlaybackCoordinator(behavior, AnimationTimeline())
    poses, displacements = [], []
    app = SimpleNamespace(
        _settings=SimpleNamespace(animation_speed=speed),
        catalog=SimpleNamespace(spec=lambda _: spec, definition=lambda _: definition, form_transition_effect=None),
        _motion=SimpleNamespace(
            advance_manual_burst=lambda _app, elapsed, _definition: displacements.append(elapsed),
            burst_travel_times=WanderMotion.burst_travel_times,
        ),
        _show_action_frame=lambda _, index, **kwargs: poses.append(index) or True,
    )
    start_ms = 47
    playback.start(action, start_ms)
    now = start_ms
    shown = [now]
    last_index = 0
    for _ in range(1, spec.frame_count * 3):
        now += playback._timeline_delay_ms(app, PlaybackOwner.MANUAL, now)
        playback.advance_manual(app, now)
        if poses[-1] != last_index:
            shown.append(now)
            last_index = poses[-1]
        if last_index == spec.frame_count - 1:
            break
    assert sorted(set(poses) - {0}) == list(range(1, 52))
    assert shown == [
        start_ms + next(ms for ms in range(spec.cycle_ms * 2) if round(ms / multiplier) >= source_ms)
        for source_ms in (spec.frame_start_ms(i) for i in range(52))
    ]
    assert all(round((at - start_ms) / multiplier) in displacements for at in shown[1:])
    if speed == "normal":
        assert max(b - a for a, b in zip(shown, shown[1:])) == 18


def test_sparse_move_schedules_intermediate_geometry_before_next_pose():
    action = "moveRight"
    spec = AnimationSpec(row=0, frame_count=5, frame_ms=42, loops=None)
    definition = PetActionDefinition(action, action, "Move", 1, spec=spec, role=ActionRole.MOVE, direction=1)
    behavior = BehaviorEngine()
    behavior.trigger_manual(action)
    playback = PlaybackCoordinator(behavior, AnimationTimeline())
    app = SimpleNamespace(
        _settings=SimpleNamespace(animation_speed="normal"),
        catalog=SimpleNamespace(spec=lambda _: spec, definition=lambda _: definition),
        _motion=SimpleNamespace(),
    )
    playback.start(action, 0)
    delays = [playback._timeline_delay_ms(app, PlaybackOwner.MANUAL, elapsed) for elapsed in (0, 16, 32)]
    assert delays == [16, 16, 10]


def test_live_gaze_throttles_animation_timer_when_settled_and_wakes_on_cursor_move(qapp, monkeypatch):
    cursor = [QPoint(900, 300)]

    class ControlledCursor:
        @staticmethod
        def pos():
            return QPoint(cursor[0])

    monkeypatch.setattr("shiyi_desktop_pet.app.QCursor", ControlledCursor)
    settings = replace(AppSettings(), wander_enabled=False, gaze_enabled=True, gaze_mode="always")
    controller, _, _, _, _ = _controller(qapp, settings=settings)
    controller.animation_timer.stop()
    controller.gaze_timer.stop()
    clock = [1_000]
    controller._now_ms = lambda: clock[0]
    controller._last_cursor_move_ms = 1_000
    controller._last_cursor_position = QPoint(cursor[0])

    sync_calls = []
    orig_sync = controller._sync_animation_timer_pacing

    def track_sync(*args, **kwargs):
        sync_calls.append(controller._playback.next_frame_delay_ms(controller, clock[0]))
        return orig_sync(*args, **kwargs)

    monkeypatch.setattr(controller, "_sync_animation_timer_pacing", track_sync)

    try:
        # First gaze tick activates gaze -> 16 ms
        controller._gaze_tick()
        assert controller._playback.live_gaze_active is True
        assert controller._playback.next_frame_delay_ms(controller, clock[0]) == 16

        # Advance still cursor until smoother converges -> throttles to 250 ms
        for _ in range(10):
            clock[0] += 50
            controller._gaze_tick()
        assert controller._playback.next_frame_delay_ms(controller, clock[0]) == 250

        # Cursor moves -> immediately wakes back to 16 ms and resyncs timer!
        sync_calls.clear()
        cursor[0] = QPoint(200, 700)
        clock[0] += 50
        controller._gaze_tick()
        assert controller._playback.next_frame_delay_ms(controller, clock[0]) == 16
        assert sync_calls == [16]
    finally:
        controller.shutdown()


class _MovableAnchor(QWidget):
    def body_global_rect(self):
        return QRect(self.mapToGlobal(QPoint(0, 0)), self.size())


def test_speech_bubble_caches_screens_and_skips_update_on_pure_translation(qapp, qtbot, monkeypatch):
    pet = _MovableAnchor()
    qtbot.addWidget(pet)
    work = qapp.primaryScreen().availableGeometry()
    pet.resize(100, 80)
    pet.move(work.center().x(), work.center().y())
    pet.show()

    bubble = SpeechBubbleWindow(pet)
    qtbot.addWidget(bubble)
    bubble.show_text("一曲清音涤尘嚣。")
    qapp.processEvents()
    assert bubble.isVisible()

    screen_queries = [0]
    orig_screens = QGuiApplication.screens

    def counting_screens():
        screen_queries[0] += 1
        return orig_screens()

    monkeypatch.setattr(QGuiApplication, "screens", staticmethod(counting_screens))

    update_calls = [0]
    orig_update = bubble.update

    def counting_update(*args, **kwargs):
        update_calls[0] += 1
        return orig_update(*args, **kwargs)

    monkeypatch.setattr(bubble, "update", counting_update)

    # Redundant reanchor with unchanged body -> 0 screen queries, 0 updates
    bubble.reanchor()
    assert screen_queries[0] == 0
    assert update_calls[0] == 0

    # Pure horizontal translation near screen center (tail_x stays centered, size unchanged)
    for step in range(1, 10):
        pet.move(work.center().x() + step * 5, work.center().y())
        bubble.reanchor()
    assert screen_queries[0] == 0
    assert update_calls[0] == 0

    # Clamped near left screen edge -> tail_x shifts -> MUST repaint!
    pet.move(work.left() + 2, work.center().y())
    bubble.reanchor()
    assert screen_queries[0] == 0
    assert update_calls[0] >= 1

    # Screen change invalidates cached screen areas and triggers re-query
    bubble._on_screens_changed()
    assert screen_queries[0] == 1


def test_wander_motion_caches_screen_area_during_move_and_burst_and_invalidates_on_reset():
    area = Rect(0, 0, 1920, 1080)
    pos = [Point(400.0, 300.0)]
    area_queries = [0]

    def current_area():
        area_queries[0] += 1
        return area

    burst_def = PetActionDefinition(
        "burstRight",
        "burstRight",
        "Burst",
        1,
        spec=AnimationSpec(row=0, frame_count=10, frame_ms=16, loops=1),
        role=ActionRole.BURST_MOVE,
        direction=1,
        travel_start_frame=1,
        travel_end_frame=8,
        travel_distance_ratio=0.4,
    )
    app = SimpleNamespace(
        catalog=SimpleNamespace(
            burst_footprint_width=None,
            spec=lambda _aid: burst_def.spec,
        ),
        _settings=SimpleNamespace(scale_percent=100, movement_speed="normal"),
        _pet_size=lambda: Size(192.0, 208.0),
        _pet_position=lambda: pos[0],
        _current_screen_area=current_area,
        _move_window=lambda p: pos.__setitem__(0, Point(round(p.x), round(p.y))),
    )
    motion = WanderMotion(WanderPlanner(random=None))

    # 1. Continuous horizontal move: 10 ticks -> only 1 screen area query!
    rem = 0.0
    for _ in range(10):
        rem = motion.advance_horizontal_move(app, 1, 0.016, rem)
    assert area_queries[0] == 1

    # 2. reset() invalidates cached screen area
    motion.reset()
    rem = motion.advance_horizontal_move(app, 1, 0.016, 0.0)
    assert area_queries[0] == 2

    # 3. Manual burst: prepare + 10 advance ticks + finish -> only 1 query for entire burst!
    area_queries[0] = 0
    motion.prepare_manual_burst(app, burst_def)
    for tick in range(10):
        motion.advance_manual_burst(app, tick * 16, burst_def)
    motion.finish_manual_burst(app, snap=True)
    assert area_queries[0] == 1

    # 4. finish_manual_burst cleared the cache -> next move queries fresh area
    motion.advance_horizontal_move(app, 1, 0.016, 0.0)
    assert area_queries[0] == 2

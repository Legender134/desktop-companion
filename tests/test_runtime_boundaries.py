from dataclasses import replace
import json
from pathlib import Path
from random import Random
from shutil import copytree
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QPoint

import shiyi_desktop_pet.app as app_module
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionRole, PetActionDefinition
from shiyi_desktop_pet.multiform import MultiformController
from shiyi_desktop_pet.pet_presentation import BodyAlphaCache, HoverSnapshot
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.playback_coordinator import PlaybackCoordinator, PlaybackOwner
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.settings import AppSettings, SettingsStore
from shiyi_desktop_pet.wander import WanderTarget
from shiyi_desktop_pet.wander_motion import transition_action

from app_support import (
    FakeHook,
    FakeStartup,
    FakeTray,
    MemorySettingsStore,
    _StaticPetRegistry,
    _controller,
    _install_test_pet,
)
from multiform_app_support import _multiform_controller, _multiform_definition


def test_playback_priority_keeps_scripted_and_suspended_modes_above_fixed_look():
    for mode in (BehaviorMode.DRAGGING, BehaviorMode.SHUTTING_DOWN):
        assert PlaybackCoordinator.frame_owner(
            mode, fixed_look=True, wander_target=True
        ) is PlaybackOwner.SUSPENDED
    assert PlaybackCoordinator.frame_owner(
        BehaviorMode.SCRIPTED_SEQUENCE, fixed_look=True, wander_target=True
    ) is PlaybackOwner.SCRIPTED
    assert PlaybackCoordinator.frame_owner(
        BehaviorMode.MANUAL_ACTION, fixed_look=True, wander_target=True
    ) is PlaybackOwner.FIXED_LOOK
    assert PlaybackCoordinator.frame_owner(
        BehaviorMode.WANDER, fixed_look=False, wander_target=True
    ) is PlaybackOwner.WANDER


@pytest.mark.parametrize("owner", ("manual", "scripted", "dragging", "quitting"))
def test_late_wander_callbacks_leave_current_playback_untouched(qapp, tmp_path, owner):
    settings = AppSettings(pet_id="runtime-forms", wander_enabled=True, gaze_enabled=False)
    app, *_ = _multiform_controller(qapp, tmp_path, settings=settings)
    app._audio_player = Mock(spec=ActionAudioPlayer)
    now = [0]
    app._now_ms = lambda: now[0]
    try:
        app.start(startup=True)
        app.animation_timer.stop()
        app.gaze_timer.stop()
        if owner == "manual":
            app.trigger_action("spell")
        elif owner == "scripted":
            app.trigger_sequence("ritual")
        elif owner == "dragging":
            app._begin_drag()
        else:
            app.behavior.begin_shutdown()

        position = app._pet_position()
        old_frame = app.window.current_frame
        old_action = app.timeline.action, app.timeline.started_ms
        old_mode = app.behavior.mode
        timers = app.wander_timer.isActive(), app.autonomous_timer.isActive()
        rng_state = app._rng.getstate()
        app._audio_player.reset_mock()
        now[0] = 10_000

        app.begin_wander()
        assert app.wander_target is None

        # Simulate a queued update still carrying the previous trajectory.
        stale_target = Point(position.x - 25, position.y)
        app._wander_target = stale_target
        app._wander_direction = -1
        app._wander_area = app._current_screen_area()
        app._wander_action = "humanLeft"
        app._wander_phase = "land"
        app._advance_wander(now[0], 0.1)
        app._playback.finish_wander(app, now[0], stale_target)

        assert app.wander_target == stale_target and app._wander_phase == "land"
        assert app._pet_position() == position and app.window.current_frame is old_frame
        assert (app.timeline.action, app.timeline.started_ms) == old_action
        assert app.behavior.mode is old_mode
        assert (app.wander_timer.isActive(), app.autonomous_timer.isActive()) == timers
        assert app._rng.getstate() == rng_state
        assert not app._audio_player.mock_calls
    finally:
        app.shutdown()


def test_coordinator_orders_normal_takeoff_travel_landing_and_idle(qapp, tmp_path, monkeypatch):
    definition = _multiform_definition(tmp_path)
    definition = replace(
        definition,
        actions=tuple(
            replace(action, autoplay_weight=1, takeoff_action="changeEnter", land_action="changeExit")
            if action.action_id == "humanRight" else action
            for action in definition.actions
        ),
    )
    app, *_ = _controller(
        qapp,
        settings=AppSettings(
            pet_id=definition.pet_id, wander_enabled=True, gaze_enabled=False,
            auto_form_switch_enabled=False,
        ),
        pet_registry=_StaticPetRegistry(definition),
        catalog_factory=None,
    )
    try:
        now = [0]
        app._now_ms = lambda: now[0]
        app._rng = SimpleNamespace(randint=lambda low, high: low, random=lambda: 1.0)
        app._move_window(Point(100, 100))
        target = Point(125, 100)
        monkeypatch.setattr(
            app.wander_planner, "choose_target", lambda *args, **kwargs: WanderTarget(target, 1)
        )
        starts = []
        app.timeline._on_start = starts.append

        app.begin_wander()
        assert app._wander_phase == "takeoff" and app.timeline.action == "changeEnter"
        app.begin_wander()
        assert starts == ["changeEnter"]
        now[0] = app.catalog.spec("changeEnter").cycle_ms
        app._advance_wander(now[0], 0.1)
        assert app._wander_phase == "travel" and app.timeline.action == "humanRight"
        now[0] += 300
        app._advance_wander(now[0], 0.3)
        assert app._wander_phase == "land" and app.timeline.action == "changeExit"
        assert app._pet_position() == target
        now[0] += app.catalog.spec("changeExit").cycle_ms
        app._advance_wander(now[0], 0.1)
        assert app.wander_target is None and app.wander_timer.isActive()
        assert starts == ["changeEnter", "humanRight", "changeExit", "humanIdle"]
    finally:
        app.shutdown()


@pytest.mark.parametrize("mode", ("scripted", "dragging", "quitting"))
def test_expired_live_look_preserves_timeline_and_audio_owned_by_other_modes(
    qapp, tmp_path, monkeypatch, mode
):
    cursor_position = [QPoint(150, 150)]
    cursor = SimpleNamespace(pos=lambda: cursor_position[0])
    monkeypatch.setattr(app_module, "QCursor", cursor)
    controller, *_ = _multiform_controller(qapp, tmp_path, settings=AppSettings(pet_id="runtime-forms"))
    controller._audio_player = Mock(spec=ActionAudioPlayer)
    now = [0]
    controller._now_ms = lambda: now[0]
    try:
        controller.start(startup=True)
        controller.animation_timer.stop()
        controller.gaze_timer.stop()
        cursor_position[0] = QPoint(151, 150)
        controller._gaze_tick()
        assert controller.behavior.mode is BehaviorMode.GAZE
        if mode == "scripted":
            controller.trigger_sequence("ritual")
        elif mode == "dragging":
            controller._begin_drag()
        else:
            controller.behavior.begin_shutdown()
        runtime_mode = controller.behavior.mode
        playback = controller.timeline.action, controller.timeline.started_ms
        timers = controller.wander_timer.isActive(), controller.autonomous_timer.isActive()
        controller._audio_player.reset_mock()

        now[0] = 8_000
        controller._gaze_tick()

        assert controller.behavior.gaze_degrees is None
        assert controller.behavior.mode is runtime_mode
        assert (controller.timeline.action, controller.timeline.started_ms) == playback
        assert (controller.wander_timer.isActive(), controller.autonomous_timer.isActive()) == timers
        assert not controller._audio_player.mock_calls
    finally:
        controller.shutdown()


def test_fixed_look_cancels_showcase_and_releases_playback(qapp):
    controller, *_ = _controller(qapp)
    try:
        controller.start_showcase()
        assert controller._showcase_active
        assert controller.behavior.mode is BehaviorMode.MANUAL_ACTION

        controller.dispatch_menu(MenuCommand("look", 90.0))

        assert not controller._showcase_active
        assert controller.behavior.mode is BehaviorMode.GAZE
        assert controller.behavior.current_action is None
        assert controller.timeline.action == controller.catalog.idle_action_for(controller._current_form())
    finally:
        controller.shutdown()


@pytest.mark.parametrize("looping_clip", ("changeEnter", "foxResident", "changeExit"))
def test_transformation_phases_keep_their_manifest_loop(qapp, tmp_path, looping_clip):
    definition = _multiform_definition(tmp_path)
    definition = replace(
        definition,
        actions=tuple(
            replace(action, spec=replace(action.spec, loops=None, frame_count=2))
            if action.action_id == looping_clip else action
            for action in definition.actions
        ),
    )
    app, *_ = _controller(
        qapp,
        settings=AppSettings(pet_id=definition.pet_id, gaze_enabled=False),
        pet_registry=_StaticPetRegistry(definition),
        catalog_factory=None,
    )
    now = [0]
    app._now_ms = lambda: now[0]
    try:
        app.trigger_transformation("whiteFoxChange")
        for clip in ("changeEnter", "foxResident"):
            if app.timeline.action == looping_clip:
                break
            assert app.timeline.action == clip
            now[0] += app.catalog.spec(clip).cycle_ms
            app._animation_tick()
        assert app.timeline.action == looping_clip
        started = app.timeline.started_ms
        form = app.multiform.current_form
        spec = app.catalog.spec(looping_clip)
        assert spec.loops is None
        first_frame = app.catalog.rendered_frames(looping_clip, app._effects_quality())[0]

        for cycles in (1, 6):
            now[0] = started + spec.cycle_ms * cycles
            app._render_current_frame()
            assert app.window.current_frame.identity == first_frame.identity
            app._animation_tick()
            assert app.window.current_frame.identity == first_frame.identity
            assert (app.timeline.action, app.timeline.started_ms) == (looping_clip, started)
            assert app.multiform.current_form == form and app.multiform.busy
            assert app.behavior.mode is BehaviorMode.SCRIPTED_SEQUENCE
    finally:
        app.shutdown()


def test_body_alpha_cache_evicts_by_recency_and_does_not_invalidate_snapshots():
    cache = BodyAlphaCache(max_entries=2, max_bytes=8)
    cache[("a",)] = (b"\xff\0\0\0", 4)
    cache[("b",)] = (b"\0\0\0\0", 4)
    alpha, stride = cache.lookup(("a",))
    snapshot = HoverSnapshot(alpha, 1, 1, stride, 1, -2, 0, True, -2, 0)
    cache[("c",)] = (b"\0", 1)
    assert tuple(cache) == (("a",), ("c",))
    assert cache.byte_count == 5
    cache[("c",)] = (b"\0" * 8, 8)
    assert tuple(cache) == (("c",),)
    cache[("oversize",)] = (b"\0" * 9, 9)
    assert list(cache.values()) == [(b"\0" * 8, 8)]
    cache.clear()
    assert cache.byte_count == 0
    assert snapshot.hit_test()


def test_flight_uses_only_declared_transitions():
    move = PetActionDefinition(
        "bellMoveRight", "bellMoveRight", "travel", 1,
        role=ActionRole.MOVE,
        takeoff_action="unusuallyNamedTakeoff",
    )
    catalog = SimpleNamespace(
        definition=lambda _: move,
        action_ids=("bellTakeoffRight", "bellLandRight", "unusuallyNamedTakeoff"),
    )
    assert transition_action(catalog, move.action_id, "takeoff") == "unusuallyNamedTakeoff"
    assert transition_action(catalog, move.action_id, "land") is None


def test_songyu_movement_resolves_compatible_takeoff_and_landing_from_manifest(tmp_path):
    source = resource_root() / "pets/songyu"
    pack = copytree(source, tmp_path / "songyu")
    manifest_file = pack / "pet.json"
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    actions = manifest["actions"]
    for action in ("moveRight", "moveLeft", "bellMoveRight", "bellMoveLeft"):
        del actions[action]["takeoffAction"]
        del actions[action]["landAction"]
    actions["moveRight"]["takeoffAction"] = "gentleSmile"
    actions["bellMoveLeft"]["autoplayWeight"] = 0
    del actions["takeoffLeft"]
    manifest["forms"]["default"]["interactionActions"].remove("takeoffLeft")
    manifest_file.write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    snapshot = PetRegistry(tmp_path, None).refresh()
    assert not snapshot.issues
    definition = snapshot.by_id("songyu")
    assert definition is not None
    catalog = AnimationCatalog.load_definition(definition)
    for movement, takeoff, land in (
        ("moveRight", "gentleSmile", "landRight"),
        ("moveLeft", None, "landLeft"),
        ("bellMoveRight", "bellTakeoffRight", "bellLandRight"),
        ("bellMoveLeft", None, None),
    ):
        assert transition_action(catalog, movement, "takeoff") == takeoff
        assert transition_action(catalog, movement, "land") == land


@pytest.mark.parametrize("hold_after_queue", (False, True))
def test_queued_form_uses_latest_auto_form_setting(tmp_path, hold_after_queue):
    definition = _multiform_definition(tmp_path)
    first = definition.transformations[0]
    next_form = replace(definition.forms[-1], key="alternate")
    next_transformation = replace(
        first, key="alternateChange", to_form="alternate", enter_action="alternateEnter"
    )
    controller = MultiformController(
        default_form=definition.default_form,
        forms=definition.forms + (next_form,),
        transformations=definition.transformations + (next_transformation,),
        sequences=(),
        rng=Random(1),
    )
    assert controller.request_transformation(
        first.key, manual=True, now_ms=0, hold_form=not hold_after_queue
    ).action == first.enter_action
    assert controller.request_transformation(
        next_transformation.key, manual=True, now_ms=1, hold_form=not hold_after_queue
    ) is None
    controller.set_hold_form(hold_after_queue)

    first_boundary = controller.action_finished(2)
    if hold_after_queue:
        assert first_boundary.action == first.exit_action
    else:
        assert first_boundary.action in {choice.action_id for choice in first.resident_actions}
        assert controller.action_finished(first.max_duration_ms + 1).action == first.exit_action

    next_enter = controller.action_finished(first.max_duration_ms + 2)
    assert next_enter.action == "alternateEnter"
    next_boundary = controller.action_finished(first.max_duration_ms + 3)
    assert controller.current_form == "alternate"
    assert controller.busy is not hold_after_queue
    if hold_after_queue:
        assert next_boundary.action is None
    else:
        assert next_boundary.action in {choice.action_id for choice in first.resident_actions}


@pytest.mark.parametrize("failure", ("catalog", "multiform", "scheduler", "audio", "window", "tray", "settings"))
def test_pet_menu_rolls_back_failed_switch_without_interrupting_wander(
    qapp, tmp_path, monkeypatch, failure
):
    bundled = resource_root() / "pets"
    single_form = PetRegistry(bundled, None).refresh().by_id("shiyi")
    target = _multiform_definition(tmp_path)
    if failure == "multiform":
        target = replace(target, forms=target.forms + (replace(target.forms[-1], key="noExit"),))

    def fail(*args, **kwargs):
        raise RuntimeError(failure)

    def load(definition):
        if failure == "catalog" and definition is target:
            fail()
        return AnimationCatalog.load_definition(definition)

    store = MemorySettingsStore(replace(AppSettings(), wander_enabled=True))
    audio = Mock(spec=ActionAudioPlayer)
    controller = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=_StaticPetRegistry(single_form, target),
        catalog_loader=load,
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        random=Random(1),
        audio_player=audio,
    )
    try:
        controller.start(startup=True)
        controller.animation_timer.stop()
        controller.gaze_timer.stop()
        controller._move_window(Point(100, 100))
        destination = Point(160, 100)
        monkeypatch.setattr(
            controller.wander_planner, "choose_target", lambda *args, **kwargs: WanderTarget(destination, 1)
        )
        controller.begin_wander()
        assert controller.wander_target == destination
        controller.wander_timer.start(39_000)
        controller.autonomous_timer.start(41_000)
        audio.reset_mock()
        old_frame = controller.window.current_frame
        old_pos = QPoint(controller.window.pos())
        old_snapshot = controller.hover_snapshot
        old_catalog = controller.catalog
        old_runtime = controller.multiform
        old_scheduler = controller.form_autoplay
        old_timeline = controller.timeline.action, controller.timeline.started_ms
        old_random = controller._rng.getstate()
        old_icon = controller.tray.companion_icons[-1]
        old_presentation = controller._presentation

        with monkeypatch.context() as patch:
            if failure == "scheduler":
                patch.setattr(app_module, "AutoplayBucketScheduler", fail)
            elif failure == "audio":
                patch.setattr(audio, "prepare_wav_cache", Mock(side_effect=fail))
            elif failure == "window":
                set_frame = controller.window.set_frame

                def fail_new_frame(frame, *args, **kwargs):
                    set_frame(frame, *args, **kwargs)
                    if frame is not old_frame:
                        fail()

                patch.setattr(controller.window, "set_frame", fail_new_frame)
            elif failure == "tray":
                set_icon = controller.tray.set_companion_icon

                def fail_new_icon(image, name):
                    set_icon(image, name)
                    if name != old_icon[1]:
                        fail()

                patch.setattr(controller.tray, "set_companion_icon", fail_new_icon)
            elif failure == "settings":
                patch.setattr(store, "save", fail)

            with pytest.raises((RuntimeError, ValueError), match=failure if failure != "multiform" else "noExit"):
                controller.dispatch_menu(MenuCommand("pet", target.pet_id))

        assert controller.catalog is old_catalog
        assert controller.window._catalog is old_catalog
        assert controller.window.current_frame is old_frame
        assert controller.window.pos() == old_pos
        assert controller.hover_snapshot is old_snapshot
        assert controller._presentation is old_presentation
        assert controller.tray.companion_icons[-1] == old_icon
        assert controller.settings.pet_id == "shiyi"
        assert controller.multiform is old_runtime
        assert controller.form_autoplay is old_scheduler
        assert controller.behavior.mode is BehaviorMode.WANDER
        assert controller.wander_target == destination
        assert (controller.timeline.action, controller.timeline.started_ms) == old_timeline
        assert controller._rng.getstate() == old_random
        assert controller.wander_timer.isActive() and controller.wander_timer.interval() == 39_000
        assert controller.autonomous_timer.isActive() and controller.autonomous_timer.interval() == 41_000
        assert not store.saved
        audio.stop.assert_not_called()
        audio.play.assert_not_called()
        audio.clear_cache.assert_not_called()
        audio.install_wav_cache.assert_not_called()
        if failure in {"window", "tray", "settings"}:
            audio.discard_wav_cache.assert_called_once_with(audio.prepare_wav_cache.return_value)
    finally:
        controller.shutdown()


def test_failed_refresh_keeps_the_previous_registry_and_reuses_selected_catalog(
    qapp, tmp_path, monkeypatch
):
    bundled_root = tmp_path / "bundled"
    user_root = tmp_path / "user"
    _install_test_pet(bundled_root, "shiyi", "Shiyi")
    loaded = []

    def load(definition):
        catalog = AnimationCatalog.load_definition(definition)
        loaded.append(catalog)
        return catalog

    registry = PetRegistry(bundled_root, user_root, validator=load)
    store = MemorySettingsStore()
    controller = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=registry,
        catalog_loader=load,
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        audio_player=Mock(spec=ActionAudioPlayer),
    )
    try:
        previous_snapshot = registry.snapshot
        previous_catalog = controller.catalog
        assert loaded == [previous_catalog]
        _install_test_pet(user_root, "newpet", "New Pet")

        def fail_save(settings):
            raise OSError("settings unavailable")

        with monkeypatch.context() as patch:
            patch.setattr(store, "save", fail_save)
            with pytest.raises(OSError, match="settings unavailable"):
                controller.dispatch_menu(MenuCommand("refresh_pets"))
        assert registry.snapshot is previous_snapshot
        assert controller.pet_choices == previous_snapshot.choices
        assert controller.catalog is previous_catalog
        assert [catalog.pet_id for catalog in loaded].count("shiyi") == 2
        assert [catalog.pet_id for catalog in loaded].count("newpet") == 1

        loaded.clear()
        controller.dispatch_menu(MenuCommand("refresh_pets"))
        assert registry.snapshot is not previous_snapshot
        assert controller.pet_choices == registry.snapshot.choices
        assert controller.catalog is next(catalog for catalog in loaded if catalog.pet_id == "shiyi")
        assert sorted(catalog.pet_id for catalog in loaded) == ["newpet", "shiyi"]
    finally:
        controller.shutdown()


def test_refresh_with_unreadable_user_root_keeps_the_selected_pet(
    qapp, tmp_path, monkeypatch
):
    bundled_root = tmp_path / "bundled"
    user_root = tmp_path / "user"
    _install_test_pet(bundled_root, "shiyi", "Shiyi")
    _install_test_pet(user_root, "newpet", "New Pet")
    registry = PetRegistry(bundled_root, user_root, validator=AnimationCatalog.load_definition)
    store = MemorySettingsStore(AppSettings(pet_id="newpet", wander_enabled=True))
    controller = DesktopPetApplication(
        qapp,
        settings_store=store,
        startup_manager=FakeStartup(),
        pet_registry=registry,
        hook_factory=FakeHook,
        tray_factory=FakeTray,
        audio_player=Mock(spec=ActionAudioPlayer),
    )
    try:
        previous_snapshot = registry.snapshot
        previous_catalog = controller.catalog
        iterdir = Path.iterdir

        def fail_user_root(path):
            if path == user_root:
                raise PermissionError("root unavailable")
            return iterdir(path)

        controller.wander_timer.start(39_000)
        controller.autonomous_timer.start(41_000)
        with monkeypatch.context() as patch:
            patch.setattr(Path, "iterdir", fail_user_root)
            controller.dispatch_menu(MenuCommand("refresh_pets"))
        assert controller.settings.pet_id == "newpet"
        assert controller.catalog is previous_catalog
        assert registry.snapshot is previous_snapshot
        assert controller.pet_choices == previous_snapshot.choices
        assert controller.wander_timer.isActive() and controller.wander_timer.interval() == 39_000
        assert controller.autonomous_timer.isActive() and controller.autonomous_timer.interval() == 41_000
        assert not store.saved
        assert controller.tray.messages[-1][1] == "无法扫描全部宠物目录，继续使用当前宠物。"
    finally:
        controller.shutdown()


@pytest.mark.parametrize("requested_id", ("newpet", "NEWPET"))
@pytest.mark.parametrize("restore_access", (False, True))
def test_startup_with_temporarily_unreadable_saved_pet_preserves_preference(
    qapp, tmp_path, monkeypatch, restore_access, requested_id
):
    bundled_root = tmp_path / "bundled"
    user_root = tmp_path / "user"
    _install_test_pet(bundled_root, "shiyi", "Shiyi")
    preferred = _install_test_pet(user_root, "newpet", "New Pet") / "pet.json"
    registry = PetRegistry(bundled_root, user_root, validator=AnimationCatalog.load_definition)
    store = MemorySettingsStore(AppSettings(pet_id=requested_id))
    read_text = Path.read_text

    def fail_manifest(path, *args, **kwargs):
        if path == preferred:
            raise PermissionError("preferred pet temporarily unavailable")
        return read_text(path, *args, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "read_text", fail_manifest)
        controller = DesktopPetApplication(
            qapp,
            settings_store=store,
            startup_manager=FakeStartup(),
            pet_registry=registry,
            hook_factory=FakeHook,
            tray_factory=FakeTray,
            audio_player=Mock(spec=ActionAudioPlayer),
        )
    try:
        assert controller.catalog.pet_id == "shiyi"
        assert not store.saved
        assert registry.snapshot.scan_complete
        assert registry.snapshot.unavailable_pet_ids == {"newpet"}
        if restore_access:
            controller.dispatch_menu(MenuCommand("refresh_pets"))
            assert controller.catalog.pet_id == "newpet"
            assert store.saved[-1].pet_id == "newpet"
    finally:
        controller.shutdown()
    assert store.saved[-1].pet_id == ("newpet" if restore_access else requested_id)


def test_refresh_keeps_playback_and_ini_while_selected_atlas_is_locked(
    qapp, tmp_path, exclusive_read_lock
):
    bundled = tmp_path / "bundled"
    user = tmp_path / "user"
    _install_test_pet(bundled, "shiyi", "Shiyi")
    atlas = _install_test_pet(user, "copycat", "Copycat") / "spritesheet.webp"
    registry = PetRegistry(bundled, user, validator=AnimationCatalog.load_definition)
    ini = tmp_path / "settings.ini"
    store = SettingsStore(ini)
    store.save(AppSettings(pet_id="COPYCAT"))
    controller = DesktopPetApplication(
        qapp, settings_store=store, startup_manager=FakeStartup(), pet_registry=registry,
        hook_factory=FakeHook, tray_factory=FakeTray, audio_player=Mock(spec=ActionAudioPlayer),
    )
    try:
        controller.start(startup=True)
        controller.trigger_action(controller.catalog.action_ids[4])
        catalog = controller.catalog
        previous_snapshot = registry.snapshot
        frame = controller.window.current_frame
        playback = controller.timeline.action, controller.timeline.started_ms
        previous_ini = ini.read_bytes()
        controller._audio_player.reset_mock()
        with exclusive_read_lock(atlas):
            controller.dispatch_menu(MenuCommand("refresh_pets"))
            assert controller.catalog is catalog and controller.window.current_frame is frame
            assert registry.snapshot is previous_snapshot
            assert (controller.timeline.action, controller.timeline.started_ms) == playback
            assert ini.read_bytes() == previous_ini and not controller._audio_player.mock_calls

        controller.dispatch_menu(MenuCommand("refresh_pets"))
        assert controller.catalog is not catalog and controller.catalog.pet_id == "copycat"
        assert store.load().pet_id == "copycat"
    finally:
        controller.shutdown()

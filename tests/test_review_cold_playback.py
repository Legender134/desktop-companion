"""Exercise cold WebP reads and exact-pose publication on the real runtime paths."""

import hashlib
from io import BytesIO
import json
from threading import Event, Thread, get_ident
from zipfile import ZipFile

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QTimer
from PySide6.QtGui import QColor, QImage, QImageReader

from app_support import _controller
from shiyi_desktop_pet import _animation_atlas
from shiyi_desktop_pet.animation_catalog import AnimationCatalog
from shiyi_desktop_pet.async_preloader import compact_rendered_frame, scale_surface
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.hd_pack_service import PackFileAccess
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_store_service import CloudPackVariant, download_and_install_store_pack
from shiyi_desktop_pet.pet_window import PetWindow
from shiyi_desktop_pet.playback_coordinator import PlaybackCoordinator, PlaybackOwner
from shiyi_desktop_pet.settings import AppSettings
from test_lazy_atlas import _small_pack
from test_sequence_motion import AnimationClock


def _observe_cold_read(app, monkeypatch, path, gui_callback):
    """Release the first target read only after a GUI callback observes the old state."""
    entered, release = Event(), Event()
    reader = QImageReader.read
    decode = _animation_atlas._decode_webp_path_image
    reads, threads, observations = [], [], []

    def read(image_reader, *args):
        threads.append(get_ident())
        return reader(image_reader, *args)

    def decode_file(file, *args):
        reads.append(file)
        if file == path and not entered.is_set():
            entered.set()
            assert release.wait(2), "the GUI must dispatch during a cold WebP read"
        return decode(file, *args)

    def observe():
        if release.is_set():
            return
        if not entered.is_set():
            QTimer.singleShot(1, app._host_root, observe)
            return
        try:
            observations.append(gui_callback())
        finally:
            release.set()

    monkeypatch.setattr(QImageReader, "read", read)
    monkeypatch.setattr(_animation_atlas, "_decode_webp_path_image", decode_file)
    QTimer.singleShot(0, app._host_root, observe)
    return release, reads, threads, observations


@pytest.mark.parametrize("stale", [False, True])
@pytest.mark.parametrize("bundled", [False, True])
def test_cold_switch_retains_surface_and_revalidates_selection(qapp, tmp_path, monkeypatch, stale, bundled):
    opening = tmp_path / "bundled"
    installed = tmp_path / "installed"
    _small_pack(opening, ("character",), "firstPet")
    target = _small_pack(opening if bundled else installed, ("character",), "nextPet")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(opening, installed),
                          settings=AppSettings(pet_id="firstPet", sound_enabled=False))
    pet = app.primary_instance
    old = pet.window.current_frame
    gui = get_ident()

    def observe():
        visible = pet.window.current_frame
        if stale:
            pet._switch_pet("firstPet")
        return visible

    release, _, threads, observations = _observe_cold_read(app, monkeypatch, target / "character.webp", observe)
    try:
        app.dispatch_menu(MenuCommand("pet", "nextPet"))
        assert threads and all(thread != gui for thread in threads)
        assert observations == [old]
        if stale:
            assert pet.pet_id == "firstPet" and pet.window.current_frame is old
        else:
            assert pet.pet_id == "nextPet" and not pet._pet_icon.isNull()
            assert pet.window.current_frame.identity == pet.catalog.frame_request_key("rest", 0)
    finally:
        release.set()
        app.shutdown()


@pytest.mark.parametrize("stale", [False, True])
def test_cold_reload_keeps_old_surface_and_publishes_only_candidate_revision(qapp, tmp_path, monkeypatch, stale):
    pack = _small_pack(tmp_path, ("character",), "firstPet")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None),
                          settings=AppSettings(pet_id="firstPet", sound_enabled=False))
    pet = app.primary_instance
    old, previous_revision = pet.window.current_frame, pet.pack_revision
    gui = get_ident()

    def observe():
        # Status queries must acquire the install lock while the cold read is still paused.
        pending = PackFileAccess.pending_install_directories()
        retiring = PackFileAccess.retiring_install_directories()
        state = pet.window.current_frame, pet.pack_revision
        if stale:
            pet.bump_generation()
        return state, pending, retiring

    release, _, threads, observations = _observe_cold_read(app, monkeypatch, pack / "character.webp", observe)
    try:
        assert app._refresh_pets(notify=False) is not stale
        assert threads and all(thread != gui for thread in threads)
        assert observations == [((old, previous_revision), frozenset(), frozenset())]
        if stale:
            assert pet.pack_revision == previous_revision and pet.window.current_frame is old
        else:
            assert pet.pack_revision != previous_revision
            assert pet.catalog.pack_revision == pet.pack_revision
            assert pet.window.current_frame.identity == pet.catalog.frame_request_key("rest", 0)
    finally:
        release.set()
        app.shutdown()


def test_fresh_install_drains_cold_registry_scan_before_renaming(qapp, qtbot, tmp_path, monkeypatch):
    bundled = tmp_path / "bundled"
    active = _small_pack(bundled, ("character",), "firstPet")
    candidate = _small_pack(tmp_path / "download", ("character",), "newPet")
    installed = tmp_path / "installed"
    target = installed / candidate.name
    archive = BytesIO()
    with ZipFile(archive, "w") as packaged:
        for path in candidate.iterdir():
            packaged.write(path, f"{candidate.name}/{path.name}")
    payload = archive.getvalue()
    entry = CloudPackVariant(tier="standard", download_url="https://example.test/newPet.zip",
                             size_bytes=len(payload), sha256=hashlib.sha256(payload).hexdigest())
    registry = PetRegistry(bundled, installed, validator=AnimationCatalog.load_definition)
    app, *_ = _controller(qapp, pet_registry=registry,
                          settings=AppSettings(pet_id="firstPet", sound_enabled=False))
    finished, cancelled = Event(), Event()
    outcomes = []

    def install():
        try:
            outcomes.append(download_and_install_store_pack(
                candidate.name, entry, installed, file_access=app._voice_files,
                opener=lambda *_args, **_kwargs: BytesIO(payload), cancel_event=cancelled,
            ))
        except Exception as error:
            outcomes.append(error)
        finally:
            finished.set()

    worker = Thread(target=install, daemon=True)

    def observe():
        worker.start()
        qtbot.waitUntil(lambda: any(change.directory == target for change in app._pack_changes))
        change = next(change for change in app._pack_changes if change.directory == target)
        return not target.exists(), any(not event.is_set() for event in change.release_barriers)

    release, _, _, observations = _observe_cold_read(app, monkeypatch, active / "character.webp", observe)
    try:
        assert not app._refresh_pets(notify=False)
        assert observations == [(True, True)]
        qtbot.waitUntil(finished.is_set)
        assert outcomes == [target]
        assert app._refresh_pets(notify=False)
        assert app._pet_snapshot.by_id(candidate.name) is not None
    finally:
        release.set()
        cancelled.set()
        if worker.ident is not None:
            worker.join(timeout=2)
        app.shutdown()


@pytest.mark.parametrize("operation", ["action", "stale-action", "ongoing", "cleanup", "transition", "gaze", "stale-gaze"])
def test_cold_nonstreaming_pose_prepares_on_worker_before_presentation(qapp, qtbot, tmp_path, monkeypatch, operation):
    pack = _small_pack(tmp_path, ("character", "secondary", "destination", "focus"), "firstPet")
    manifest_path = pack / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["forms"]["alternate"] = {
        **manifest["forms"]["default"], "idleAction": "alternateIdle", "representativeAction": "alternateIdle",
    }
    manifest["forms"]["default"]["gazeAction"] = "focusOne"
    manifest["actions"]["focusOne"].update(role="gaze", frameCount=16)
    focus = QImage(str(pack / "focus.webp"))
    focus.setPixelColor(7, 0, QColor("white"))
    focus.setPixelColor(7, 3, QColor(0, 0, 0, 0))
    assert focus.save(str(pack / "focus.webp"), "WEBP", 100)
    manifest["actions"]["alternateIdle"] = {
        **manifest["actions"]["rest"], "layers": manifest["actions"]["destinationOne"]["layers"],
    }
    manifest["actions"]["secondaryTwo"]["frameCount"] = 2
    manifest["formTransitionEffect"] = {"action": "secondaryTwo", "swapFrame": 1}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None), settings=AppSettings(
        pet_id="firstPet", sound_enabled=False, gaze_enabled=False, wander_enabled=False,
        auto_form_switch_enabled=False, autonomous_actions_enabled=False,
    ))
    pet = app.primary_instance
    gui = get_ident()
    try:
        app.start()
        pet.animation_timer.stop()
        old = pet.window.current_frame
        catalog = pet.catalog
        assert not catalog.streams_action("secondaryOne") and not catalog.streams_action("secondaryTwo")
        if operation == "cleanup":
            pet.multiform.request_form("alternate", now_ms=0, hold_form=True, switch_mode="instant")
        if operation == "stale-gaze":
            app._startup_media(lambda: catalog.rendered_frame("secondaryOne", 0))
        if operation in {"action", "stale-action", "ongoing"}:
            path = pack / "secondary.webp"
        elif operation in {"gaze", "stale-gaze"}:
            path = pack / "focus.webp"
        else:
            path = pack / "destination.webp"

        def observe():
            visible = pet.window.current_frame
            if operation == "stale-action":
                pet._cancel_playback_preload(resume_pacing=False, superseded=True)
            elif operation == "stale-gaze":
                assert pet.playback.start_speaking(pet, "secondaryOne", 1)
            return visible

        release, reads, threads, observations = _observe_cold_read(app, monkeypatch, path, observe)
        try:
            if operation in {"action", "stale-action"}:
                app.dispatch_menu(MenuCommand("action", "secondaryOne"))
                expected = old.identity if operation == "stale-action" else catalog.frame_request_key("secondaryOne", 0)
                qtbot.waitUntil(release.is_set)
                qtbot.waitUntil(lambda: pet.window.current_frame.identity == expected)
            elif operation == "ongoing":
                now = pet._now_ms()
                monkeypatch.setattr(app, "_now_ms", lambda: now)
                pet.behavior.trigger_manual("secondaryOne")
                pet._playback.start("secondaryOne", now)
                assert not pet._show_action_frame("secondaryOne", 0)
                expected = catalog.frame_request_key("secondaryOne", 0)
                qtbot.waitUntil(lambda: pet.window.current_frame.identity == expected)
            elif operation in {"gaze", "stale-gaze"}:
                app.dispatch_menu(MenuCommand("look", 90.0))
                expected = (catalog.frame_request_key("focusOne", 4) if operation == "gaze"
                            else catalog.frame_request_key("secondaryOne", 0))
            elif operation == "cleanup":
                pet._show_cleanup_frame()
                expected = ("form-cleanup", catalog.frame_request_key("alternateIdle", 0, "simplified"))
            else:
                app.dispatch_menu(MenuCommand("form", "alternate"))
                expected = catalog.frame_request_key("secondaryTwo", 0, "full", overlay=("default", "alternate"))
                assert catalog.cached_rendered_frame("alternateIdle", 0, "full") is not None
            assert path in reads
            assert threads and all(thread != gui for thread in threads)
            assert observations == [old]
            assert pet.window.current_frame.identity == expected
        finally:
            release.set()
    finally:
        app.shutdown()


def test_pet_switch_during_cold_scripted_burst_discards_the_old_pose(qapp, qtbot, tmp_path, monkeypatch):
    pack = _small_pack(tmp_path, ("character",), "firstPet")
    _small_pack(tmp_path, ("character",), "nextPet")
    manifest_path = pack / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    actions = manifest["actions"]
    actions["oldBurstRight"] = actions.pop("dashRight")
    actions["oldBurstLeft"] = dict(actions.pop("dashLeft"), mirrorOf="oldBurstRight")
    manifest["sequences"] = {"oldScript": {
        "label": "Old burst", "showInMenu": True,
        "steps": [{"action": "oldBurstRight", "repeatCount": 1, "holdMs": 0, "safeStopAfter": True}],
    }}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None), settings=AppSettings(
        pet_id="firstPet", sound_enabled=False, gaze_enabled=False, wander_enabled=False,
        autonomous_actions_enabled=False, auto_form_switch_enabled=False,
    ))
    pet = app.primary_instance
    clock = AnimationClock(app)
    try:
        app.start()
        assert app.trigger_sequence("oldScript")
        action = pet.behavior.current_action
        assert action in {"oldBurstRight", "oldBurstLeft"}
        opening = pet.window.current_frame
        assert opening.identity == pet.catalog.frame_request_key(action, 0)
        assert not pet.catalog.streams_action(action)
        pet.animation_timer.stop()
        app.render_resources.surface_cache.clear()
        assert pet.catalog.cached_rendered_frame(action, 4) is None

        def switch():
            visible = pet.window.current_frame
            # The selection itself uses the same worker lane as the blocked decode.
            QTimer.singleShot(0, app._host_root, release.set)
            app.dispatch_menu(MenuCommand("pet", "nextPet"))
            return visible

        release, reads, threads, observations = _observe_cold_read(app, monkeypatch, pack / "character.webp", switch)
        try:
            clock.tick(pet.timeline.started_ms + pet.catalog.spec(action).frame_start_ms(4))
            assert pet.pet_id == "firstPet" and pet.window.current_frame is opening
            qtbot.waitUntil(lambda: bool(observations))
            assert reads and all(thread != get_ident() for thread in threads)
            assert observations == [opening]
            assert pet.pet_id == "nextPet" and action not in pet.catalog.action_ids
            assert pet.window.current_frame.identity == pet.catalog.frame_request_key("rest", 0)
            assert pet.behavior.mode is not BehaviorMode.SCRIPTED_SEQUENCE
            assert pet._manual_burst_target is None
        finally:
            release.set()
    finally:
        app.shutdown()


def test_close_during_cold_manual_burst_tick(qapp, qtbot, tmp_path, monkeypatch):
    pack = _small_pack(tmp_path, ("character",), "firstPet")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None), settings=AppSettings(
        pet_id="firstPet", sound_enabled=False, gaze_enabled=False, wander_enabled=False,
        autonomous_actions_enabled=False, auto_form_switch_enabled=False,
    ))
    pet = app.primary_instance
    clock = AnimationClock(app)
    window = pet.window
    try:
        app.start()
        pet.trigger_action("dashRight")
        qtbot.waitUntil(lambda: pet._manual_burst_target is not None)
        action = pet.behavior.current_action
        assert pet.behavior.mode is BehaviorMode.MANUAL_ACTION
        assert not pet.catalog.streams_action(action)
        opening = window.current_frame
        assert opening.identity == pet.catalog.frame_request_key(action, 0)
        pet.animation_timer.stop()
        pet._preloader.cancel()
        app.render_resources.surface_cache.clear()
        pet.catalog.clear_frame_cache()
        assert pet.catalog.cached_rendered_frame(action, 4) is None
        next_pose = pet.timeline.started_ms + pet.catalog.spec(action).frame_start_ms(4)
        returned = False
        destroyed = []
        window.destroyed.connect(lambda: destroyed.append(True))

        def close():
            visible = window.current_frame
            closed = app.close_instance(pet.instance_id, persist=False)
            QCoreApplication.sendPostedEvents(window, QEvent.Type.DeferredDelete)
            return returned, closed, visible

        release, reads, threads, observations = _observe_cold_read(app, monkeypatch, pack / "character.webp", close)
        try:
            clock.tick(next_pose)
            returned = True
            qtbot.waitUntil(lambda: bool(observations))
            assert observations == [(True, True, opening)] and destroyed == [True]
            assert reads and all(thread != get_ident() for thread in threads)
        finally:
            release.set()
    finally:
        app.shutdown()


@pytest.mark.parametrize("switch_pet", [False, True], ids=["idle-tick", "pet-switch"])
def test_cold_cleanup_dispatches_only_to_its_origin(qapp, qtbot, tmp_path, monkeypatch, switch_pet):
    pack = _small_pack(tmp_path, ("character", "oldOnly"), "firstPet")
    _small_pack(tmp_path, ("character",), "nextPet")
    manifest_path = pack / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["sequences"] = {"prelude": {
        "label": "Prelude", "showInMenu": True,
        "steps": [{"action": "hello", "repeatCount": 1, "holdMs": 0, "safeStopAfter": True}],
    }}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None), settings=AppSettings(
        pet_id="firstPet", sound_enabled=False, gaze_enabled=False, wander_enabled=False,
        autonomous_actions_enabled=False, auto_form_switch_enabled=False, form_switch_mode="instant",
    ))
    pet = app.primary_instance
    AnimationClock(app)
    try:
        app.start()
        assert app.trigger_sequence("prelude")
        qtbot.waitUntil(lambda: pet.timeline.action == "hello")
        assert pet.multiform.busy and "oldOnlyOne" in pet.catalog.action_ids
        pet.animation_timer.stop()
        pet._preloader.cancel()
        app.render_resources.surface_cache.clear()
        pet.catalog.clear_frame_cache()
        opening = pet.window.current_frame
        calls, voice_calls = [], []
        play_action = PlaybackCoordinator.play_action

        def record(coordinator, runtime, action, **kwargs):
            calls.append((coordinator, runtime.pet_id, action))
            return play_action(coordinator, runtime, action, **kwargs)

        def during_cleanup():
            visible = pet.window.current_frame
            if switch_pet:
                # The replacement open uses the same worker lane as the cleanup pose.
                QTimer.singleShot(0, app._host_root, release.set)
                app.dispatch_menu(MenuCommand("pet", "nextPet"))
            else:
                pet.animation_timer.start(0)
                qtbot.waitUntil(lambda: pet.timeline.action == "rest")
            return visible

        def record_voice(*, action, **kwargs):
            voice_calls.append((pet.pet_id, action))
            return False

        monkeypatch.setattr(PlaybackCoordinator, "play_action", record)
        monkeypatch.setattr(AnimationCatalog, "has_voice", property(lambda catalog: True))
        monkeypatch.setattr(pet, "_speak", record_voice)
        release, _, _, observations = _observe_cold_read(app, monkeypatch, pack / "character.webp", during_cleanup)
        try:
            pet.trigger_action("oldOnlyOne", from_single_click=True)
            assert observations == [opening]
            if switch_pet:
                assert pet.pet_id == "nextPet" and "oldOnlyOne" not in pet.catalog.action_ids
                assert calls == voice_calls == []
                assert pet.window.current_frame.identity == pet.catalog.frame_request_key("rest", 0)
            else:
                assert calls == [(pet.playback, "firstPet", "oldOnlyOne")]
                assert voice_calls == [("firstPet", "oldOnlyOne")]
                qtbot.waitUntil(lambda: pet.timeline.action == "oldOnlyOne")
        finally:
            release.set()
    finally:
        app.shutdown()


def test_quality_change_retargets_cold_manual_opening(qapp, qtbot, tmp_path, monkeypatch):
    pack = _small_pack(tmp_path, ("character", "secondary"), "firstPet")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None), settings=AppSettings(
        pet_id="firstPet", sound_enabled=False, gaze_enabled=False, wander_enabled=False,
        autonomous_actions_enabled=False, auto_form_switch_enabled=False,
    ))
    pet = app.primary_instance
    clock = AnimationClock(app)
    try:
        app.start()
        opening = pet.window.current_frame
        assert not pet.catalog.streams_action("secondaryOne")

        def change_quality():
            app.dispatch_menu(MenuCommand("effects_quality", "simplified"))
            assert pet._pending_playback is PlaybackOwner.MANUAL
            return pet.window.current_frame

        release, reads, threads, observations = _observe_cold_read(app, monkeypatch, pack / "secondary.webp", change_quality)
        try:
            clock.now = 20
            app.dispatch_menu(MenuCommand("action", "secondaryOne"))
            assert pet._pending_playback is PlaybackOwner.MANUAL and not pet.animation_timer.isActive()
            qtbot.waitUntil(lambda: pet._pending_transaction is None)
            assert observations == [opening] and pack / "secondary.webp" in reads
            assert threads and all(thread != get_ident() for thread in threads)
            assert pet.window.current_frame.identity == pet.catalog.frame_request_key("secondaryOne", 0, "simplified")
            assert pet.timeline.started_ms == clock.now and pet.animation_timer.isActive()
        finally:
            release.set()
    finally:
        app.shutdown()


def test_quality_change_retargets_uncached_pose_with_resident_atlas(qapp, qtbot, tmp_path, monkeypatch):
    _small_pack(tmp_path, ("character", "secondary"), "firstPet")
    app, *_ = _controller(qapp, pet_registry=PetRegistry(tmp_path, None), settings=AppSettings(
        pet_id="firstPet", sound_enabled=False, gaze_enabled=False, wander_enabled=False,
        autonomous_actions_enabled=False, auto_form_switch_enabled=False,
    ))
    pet = app.primary_instance
    AnimationClock(app)
    entered, release = Event(), Event()
    try:
        app.start()
        catalog = pet.catalog
        app._startup_media(lambda: catalog.preload_action_atlases("secondaryOne"))
        assert catalog._atlas_cache.is_resident("secondary")
        assert catalog.cached_rendered_frame("secondaryOne", 0) is None
        old = pet.window.current_frame
        render = catalog.rendered_frame

        def pause_full_pose(action, index, effects_quality="full"):
            if (action, index, effects_quality) == ("secondaryOne", 0, "full"):
                entered.set()
                assert release.wait(2), "dispatch must return while the opening pose is prepared"
            return render(action, index, effects_quality)

        monkeypatch.setattr(catalog, "rendered_frame", pause_full_pose)
        app.dispatch_menu(MenuCommand("action", "secondaryOne"))
        qtbot.waitUntil(entered.is_set)
        assert pet.window.current_frame is old
        app.dispatch_menu(MenuCommand("effects_quality", "simplified"))
        assert pet._pending_playback is PlaybackOwner.MANUAL
        release.set()
        expected = catalog.frame_request_key("secondaryOne", 0, "simplified")
        qtbot.waitUntil(lambda: pet.window.current_frame.identity == expected)
        assert pet._pending_transaction is None and pet.animation_timer.isActive()
    finally:
        release.set()
        app.shutdown()


def test_reload_rollback_uses_displayed_surface_and_mask_after_eviction(qapp, tmp_path, monkeypatch):
    _small_pack(tmp_path, ("character",), "firstPet")
    app, store, *_ = _controller(
        qapp, pet_registry=PetRegistry(tmp_path, None),
        settings=AppSettings(pet_id="firstPet", sound_enabled=False, scale_percent=200),
        window_factory=lambda catalog: PetWindow(catalog, use_window_mask=True),
    )
    pet = app.primary_instance
    window = pet.window
    gui = get_ident()
    gui_reads = []
    read = QImageReader.read

    def observe_read(image_reader, *args):
        if get_ident() == gui:
            gui_reads.append(image_reader.fileName())
        return read(image_reader, *args)

    def fail_save(_settings):
        # Leave a compact frame whose only display-sized copy is retained by the window.
        app.render_resources.surface_cache.clear()
        raise PermissionError("injected reload save failure")

    try:
        native = window.current_frame
        scale, dpr = window.scale_percent, window.devicePixelRatioF()
        surface = scale_surface(native, scale, dpr)
        old = compact_rendered_frame(native, surface, scale, dpr)
        assert old.native_size != (old.image.width(), old.image.height())
        window.set_frame(old, scale, prescaled=surface)
        old_mask, geometry = window.mask(), window.geometry()
        assert not old_mask.isEmpty()
        old_revision = pet.pack_revision

        with monkeypatch.context() as patch:
            patch.setattr(store, "save", fail_save)
            patch.setattr(QImageReader, "read", observe_read)
            with pytest.raises(PermissionError, match="injected reload save failure"):
                app._refresh_pets(notify=False)

        assert gui_reads == []
        assert pet.pack_revision == old_revision and window.current_frame is old
        assert window.displayed_surface[0] is surface
        assert window.mask() == old_mask and window.geometry() == geometry
    finally:
        app.shutdown()

"""Wave 4 regressions for reentrant commands, device recovery and storage handoffs."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from io import BytesIO
from threading import Event, Thread
from unittest.mock import Mock
from zipfile import ZipFile

import pytest
from PySide6.QtCore import QTimer, Qt

from app_support import _install_test_pet
from shiyi_desktop_pet import _video_playback as video, hd_pack_service as hd, settings, update_service
from shiyi_desktop_pet._mf_video_decoder import VideoAssetError
from shiyi_desktop_pet._pack_archive_io import pack_content_digest
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.music_controller import MusicController
from shiyi_desktop_pet.music_pack import BUILTIN_MUSIC_CATALOG_NAME, UserMusicLibrary
from shiyi_desktop_pet.settings import AppSettings, SettingsConflictError
from test_opt_core_runtime_audit import _moving_pet
from test_opt_render_gpu_audit import _show_gpu, manual_worker, video_window
from test_settings_v11_and_multipet_lifecycle import SECOND, _addon_zip, desktop
from test_stage3b_reload import _simulate_exit, _swap
from test_ui_surfaces import library, make_app


def test_sync_save_stops_when_drain_discovers_external_edit(desktop, monkeypatch):
    start, store, _ = desktop
    app = start(AppSettings())
    external = b"[settings]\nschema_version = 11\nui_theme = dark\n"
    with monkeypatch.context() as patch:
        patch.setattr(settings.os, "fsync", lambda _: store.path.write_bytes(external))
        app.dispatch_menu(MenuCommand("ui_theme", "light"))
        assert not app._settings_conflict
        with pytest.raises(SettingsConflictError):
            app._save_settings()
    assert app._settings_conflict and app._settings_writer._conflict is not None
    with pytest.raises(SettingsConflictError):
        app._save_settings()
    assert store.path.read_bytes() == external


def test_storage_commit_keeps_edits_made_in_music_wait(desktop, tmp_path):
    start, store, source = desktop
    app = start(AppSettings(ui_theme="light"))
    app.spawn_pet("shiyi", instance_id=SECOND)
    target = tmp_path / "new-storage"
    target.mkdir()
    app._prepare_storage_switch(source, target)

    def edit():
        assert app.close_instance(SECOND)
        app.dispatch_menu(MenuCommand("ui_theme", "dark"))

    QTimer.singleShot(0, edit)
    app._commit_storage_switch(source, target, False, [], None)
    assert SECOND not in app.instances
    for state in (app.settings, store.load()):
        assert SECOND not in state.active_instances
        assert state.ui_theme == "dark" and state.pack_storage_dir == str(target)


def test_decoder_loss_replays_stationary_webp_during_warmup(video_window):
    window, worker = video_window
    presenter = window._dcomp
    presenter.recover_video_device = Mock()
    window.set_frame(window._catalog.rendered_frame("rest", 0), 100)
    assert not window.video_hw_active and len(presenter.webps) == 1
    worker.lost_device = worker.finished = True
    window._on_video_ready(worker)
    presenter.recover_video_device.assert_called_once_with()
    assert len(presenter.webps) == 2 and presenter.webps[1] == presenter.webps[0]


@pytest.mark.parametrize("interrupted_cleanup", [False, True])
def test_first_install_recovery_clears_only_proven_absence(desktop, tmp_path, interrupted_cleanup):
    start, _, root = desktop
    app = start(AppSettings())
    target = root / "pets" / "visitor"
    target.parent.mkdir(exist_ok=True, parents=True)
    unexplained = target.with_name("missing")
    transaction = _swap(target, _install_test_pet(tmp_path / "stage", "visitor", "Visitor"))
    _simulate_exit(transaction)
    if interrupted_cleanup:
        assert transaction._journal.rollback() is not None
    for path in (target, unexplained):
        app._block_unresolved_install(path)
    app._retry_pack_recovery_inventory()
    assert not transaction._journal.path.exists() and not target.exists()
    assert app._pack_recovery_pending == {unexplained}
    assert not app._pack_media_blocked(target / "pet.json")
    assert app._pack_media_blocked(unexplained / "pet.json")


def test_worker_cannot_retarget_during_failed_asset_cleanup(video_window, monkeypatch):
    window, worker = video_window
    broken = worker.video
    good = replace(broken, path=broken.path.with_name("good.mp4"))
    switches = []

    def release(_):
        assert worker.failed_asset and not worker.finished
        switches.append(worker.switch(good, 0, "auto", None))

    monkeypatch.setattr(video, "MFVideoAtlasReader", Mock(side_effect=VideoAssetError("broken")))
    monkeypatch.setattr(video, "release", release)
    worker._run()
    assert switches == [False]
    window._on_video_ready(worker)
    assert window._failed_video_assets == {broken}


@pytest.mark.parametrize("sample_hold", [False, True])
def test_speed_change_in_final_hold_keeps_original_motion_endpoint(sample_hold):
    playback, pet = _moving_pet()
    spec = replace(pet.catalog.spec("run"), hold_ms=300)
    pet.catalog.spec = lambda _: spec
    pet._runtime_hold_until_ms = None
    pet._motion.advance_horizontal_move = Mock(return_value=0)
    playback.adjusted_time(pet, 600)
    playback._advance_move(pet, 1, spec, 600, False)
    if sample_hold:
        playback._advance_move(pet, 1, spec, 770, False)
    for now, speed in ((800, "fast"), (850, "slow")):
        previous = pet._settings.animation_speed
        pet._settings = replace(pet._settings, animation_speed=speed)
        playback.speed_changed(pet, previous, now)
        playback._advance_move(pet, 1, spec, now, False)
        assert playback._move_elapsed_ms == spec.cycle_ms
    playback._advance_move(pet, 1, spec, 1200, True)
    assert sum(call.args[2] for call in pet._motion.advance_horizontal_move.call_args_list) == pytest.approx(0.72)


def test_click_through_failure_recovers_gpu_only_pose_and_input(video_window, monkeypatch):
    window, worker = video_window
    pose = _show_gpu(window, worker)
    requests = []
    window.fallback_frame_needed.connect(requests.append)
    window._dcomp.set_click_through = Mock(side_effect=OSError("lost input window"))
    resume = Mock()
    monkeypatch.setattr(window, "_sync_raster_input", resume)
    window._poll_dcomp_state()
    assert not window.hardware_accelerated and requests == [pose]
    resume.assert_called_once_with()


@pytest.mark.parametrize("kind", ["store", "hd", "addon", "music"])
def test_cached_install_never_authorizes_unrelated_directory(desktop, tmp_path, kind):
    start, _, _ = desktop
    app = start(AppSettings())
    if kind == "store":
        controller, args = app.pet_store, ("visitor", "standard")
        target, manifest = controller.user_pets_root / "visitor", "pet.json"
        remove = app._remove_store_variant
    elif kind == "hd":
        controller, args = app.hd_packs, ("visitor",)
        target, manifest = controller.hd_root / "visitor", "pet.json"
        remove = app._remove_hd_pack
    elif kind == "addon":
        controller, args = app.addon_packs, ("shiyi", "wide-spells")
        target, manifest = controller.pack_dir(*args), "addon.json"
        remove = app._remove_addon_pack
    else:
        controller, args = app.music_packs, ("ost",)
        target, manifest = controller.pack_dir(*args), BUILTIN_MUSIC_CATALOG_NAME
        remove = controller.remove_pack
    target.mkdir(parents=True)
    (target / manifest).write_text("{}")
    assert controller.is_installed(*args)
    target.rename(tmp_path / "previous")
    target.mkdir()
    personal = target / "notes.txt"
    personal.write_bytes(b"keep")
    remove(*args)
    assert not controller.is_busy
    assert personal.read_bytes() == b"keep"
    assert not list(target.parent.glob(".removal-*"))


def test_uninstall_rechecks_identity_after_media_handoff(desktop, tmp_path, monkeypatch):
    start, _, root = desktop
    target = _install_test_pet(root / "pets", "visitor", "Original")
    app = start(AppSettings())
    release = app._release_pack_media

    def replace_directory(change):
        release(change)
        target.rename(tmp_path / "original")
        replacement = _install_test_pet(target.parent, "visitor", "Different")
        (replacement / "notes.txt").write_bytes(b"keep")

    monkeypatch.setattr(app, "_release_pack_media", replace_directory)
    app._remove_store_variant("visitor", "standard")
    assert (target / "notes.txt").read_bytes() == b"keep"
    assert not list(target.parent.glob(".removal-*"))
    assert not app._pack_changes


def test_waiting_addon_update_keeps_predecessor_visible_to_hd_activation(desktop, tmp_path, monkeypatch, qtbot):
    start, _, root = desktop
    addon_root = root / "addon-packs" / "shiyi"
    addon = addon_root / "wide-spells"
    for path, duration in ((addon_root, 60), (tmp_path, 42)):
        with ZipFile(BytesIO(_addon_zip(duration))) as archive:
            archive.extractall(path)
    app = start(AppSettings())
    access = app._voice_files
    target = root / "hd-packs" / "shiyi"
    target.parent.mkdir(parents=True, exist_ok=True)
    staged = _install_test_pet(tmp_path / "hd", "shiyi", "HD")
    with access.changing(target, None, installing_pet="shiyi") as change:
        first = _swap(target, staged, access, change)

    waiting, cancel = Event(), Event()
    wait = access._install_condition.wait

    def note_wait(timeout):
        waiting.set()
        return wait(timeout)

    def update_addon():
        candidate = tmp_path / "wide-spells"
        digest, size = pack_content_digest(candidate)
        return hd.PackInstallTransaction.swap(
            addon, candidate, {"sha256": "b" * 64, "size_bytes": 123, "installed_size_bytes": size},
            access, None, content_sha256=digest, vault=root / ".desktop-companion-preserved",
            handoff=lambda: access.changing(addon, cancel, installing_pet="shiyi"),
        )

    monkeypatch.setattr(access._install_condition, "wait", note_wait)
    with ThreadPoolExecutor(max_workers=1) as pool:
        second = pool.submit(update_addon)
        try:
            assert waiting.wait(3)
            assert hd._pack_swap_busy(addon)
            assert access.pending_install_directories() == {target}
            app._verify_pack_install(app.hd_packs, "shiyi", "hd", first)
            assert first.committed and app.catalog.definition("cosmicUltimate").spec.frame_ms == 60
            qtbot.waitUntil(second.done)
            app._verify_addon_install("shiyi", "wide-spells", second.result())
            assert second.result().committed and app.catalog.pack_tier == "hd"
            assert app.catalog.definition("cosmicUltimate").spec.frame_ms == 42
        finally:
            cancel.set()
            if not first.committed:
                first.rollback()


@pytest.mark.parametrize("when", ["before-detach", "during-delete"])
def test_staging_cleanup_cannot_sweep_new_download(tmp_path, monkeypatch, when):
    root = tmp_path / "hd"
    staging = root / ".tmp"
    staging.mkdir(parents=True)
    (staging / "old").mkdir()
    stamp = staging.stat()
    before = max(stamp.st_ctime_ns, stamp.st_mtime_ns) + 1
    new = staging / "new"
    inspect, remove = update_service._path_info, update_service.shutil.rmtree

    def inspect_then_create(path):
        info = inspect(path)
        if path == staging and not new.exists():
            with hd._PACK_INSTALL_LOCK:
                new.mkdir()
                update_service.os.utime(path, ns=(before, before + 1_000_000))
        return info

    def delete_after_create(path):
        assert path != staging and not hd._PACK_INSTALL_LOCK._is_owned()
        with hd._PACK_INSTALL_LOCK:
            new.mkdir(parents=True)
        remove(path)

    if when == "before-detach":
        monkeypatch.setattr(update_service, "_path_info", inspect_then_create)
    else:
        monkeypatch.setattr(update_service.shutil, "rmtree", delete_after_create)
    update_service.cleanup_update_artifacts(tmp_path / "updates", hd_packs_dir=root, before_ns=before)
    assert new.is_dir()
    assert (staging / "old").exists() == (when == "before-detach")


def test_removed_duplicate_cannot_autoplay_from_queued_import(qtbot, tmp_path, monkeypatch):
    source = tmp_path / "track.wav"
    source.write_bytes(b"song")
    library = UserMusicLibrary(tmp_path / "library")
    music = MusicController(library)
    track, = library.import_files(*music._storage_slot(None), [source])
    published = Event()
    music._importReady.connect(lambda *_: published.set(), Qt.ConnectionType.DirectConnection)
    play = Mock()
    monkeypatch.setattr(music, "_start_track", play)
    with qtbot.waitSignal(music.importFinished):
        assert music.import_tracks_async([source]) and published.wait(3)
        assert music.remove_custom_track(track.id)
    assert not track.file.exists() and track not in music.tracks
    play.assert_not_called()


def test_shutdown_waits_for_published_music_to_be_indexed(desktop, tmp_path, monkeypatch):
    start, _, _ = desktop
    app = start(AppSettings())
    music = app.music
    library = music._library
    source = tmp_path / "track.wav"
    source.write_bytes(b"song")
    published, draining = Event(), Event()
    write, join = library._write_index, Thread.join

    def wait_for_drain(*args):
        published.set()
        assert draining.wait(3)
        write(*args)

    def observe_join(thread, timeout=None):
        if thread.name == "DesktopCompanionMusicImport":
            assert timeout is not None and 0 <= timeout <= 1
            draining.set()
        return join(thread, timeout)

    monkeypatch.setattr(library, "_write_index", wait_for_drain)
    monkeypatch.setattr(Thread, "join", observe_join)
    slot = music._storage_slot(music._context)
    try:
        assert music.import_tracks_async([source]) and published.wait(3)
        app.shutdown()
        assert draining.is_set() and music._import_worker is None
        track, = library.list_tracks(*slot)
        assert track.file.read_bytes() == b"song"
        assert not music.import_tracks_async([source])
        assert library.import_files(*slot, [source]) == [track]
    finally:
        draining.set()


@pytest.mark.parametrize("ipc", [False, True])
def test_shutdown_flushes_pending_voice_command_before_disabling_input(make_app, monkeypatch, ipc):
    app = make_app("songyu")
    monkeypatch.setattr(app.qapp, "quit", Mock())
    page = app.ui.open_hub("behavior").page
    page._voice_slider.setValue(37)
    assert page._voice_debounce.isActive()
    if ipc:
        app.handle_ipc_command("quit")
    app.shutdown()
    assert app.settings.voice_volume == 0.37
    assert app.settings_store.saved[-1].voice_volume == 0.37

"""Exercise the optimization hooks through the desktop host and real Qt surfaces."""

from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QTimer

from app_support import _install_test_pet
from shiyi_desktop_pet import app as host, hardware_capabilities as hardware, music_pack
from shiyi_desktop_pet._pack_archive_io import PackSwapJournal
from shiyi_desktop_pet.hd_pack_service import PackFileChange
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistrySnapshot
from shiyi_desktop_pet.music_pack import FormMusicDefinition, MusicPackDefinition, MusicTrackDefinition, UserMusicLibrary
from shiyi_desktop_pet.pet_store_service import CloudPetEntry, _preview_fingerprint
from shiyi_desktop_pet.settings import AppSettings, PetOverrides
from shiyi_desktop_pet.ui.previews import PetPreviewStore, _PreviewSource, _file_stamp, prepare_preview
from shiyi_desktop_pet.wallpaper_service import VerifiedWallpaper
from test_music_repertoire import _FakeAudioOutput, _PlaybackSignals
from test_settings_v11_and_multipet_lifecycle import desktop
from test_stage3b_reload import _swap
from test_ui_surfaces import button, library, make_app, quick


def test_tier_switch_decodes_only_selected_pet_and_rejects_bad_overlay(desktop, tmp_path, monkeypatch):
    start, _, root = desktop
    _install_test_pet(root / "pets", "neighbor", "Other")
    _install_test_pet(root / "hd-packs", "shiyi", "HD")
    broken = _install_test_pet(root / "uhd-packs", "shiyi", "UHD")
    app = start(AppSettings())
    registry = app.pet_registry
    registry._validator = None
    registry._preview_cache_dir = tmp_path / "previews"
    load = Mock(wraps=registry._load_catalog)
    monkeypatch.setattr(registry, "_load_catalog", load)
    app._set_pack_tier("shiyi", "hd")
    assert app.catalog.pack_tier == "hd"
    assert {call.args[0].pet_id for call in load.call_args_list} == {"shiyi"}
    active = app.catalog
    (broken / "pet.json").write_text("{}", encoding="utf-8")
    with pytest.raises(ValueError):
        app._set_pack_tier("shiyi", "uhd")
    assert app.catalog is active and app.settings.hd_pack_pets == {"shiyi"}


def test_cloud_and_local_previews_publish_in_place(make_app, tmp_path, monkeypatch, qtbot):
    app = make_app()
    app._auto_check_updates = False
    entry = CloudPetEntry("cloud", "Cloud")
    app.pet_store.catalog = (entry,)
    store = PetPreviewStore(tmp_path / "cache")
    app._pet_snapshot = replace(app._pet_snapshot, previews=store)
    hub = app.ui.open_hub("gallery")
    page = hub.page
    popover = quick(app)
    slider = popover._scale_control.slider
    slider.setSliderDown(True)
    slider.setSliderPosition(165)
    badges = Mock()
    monkeypatch.setattr(hub, "update_update_badge", badges)
    image = app.catalog.icon_image()
    preview = prepare_preview(entry.pet_id, image)
    app.pet_store._on_preview_finished(entry.pet_id, _preview_fingerprint(entry), preview)
    assert button(page, "cloudPet_cloud").preview is preview and not hub._pack_changes
    path = app.catalog.manifest_path
    stamp = _file_stamp(path)
    store.prepare(_PreviewSource("shiyi", path, path, (0, 0), stamp, stamp), lambda: image)
    threads = []
    prepare = host.prepare_pending_preview

    def record(*args):
        threads.append(get_ident())
        return prepare(*args)

    monkeypatch.setattr(host, "prepare_pending_preview", record)
    app._warm_next_preview()
    job = app._preview_job[2]
    qtbot.waitUntil(job.done)
    app._warm_next_preview()
    assert threads and get_ident() not in threads and job.result().png
    assert hub.page is page and button(page, "pet_shiyi").preview is store.get("shiyi")
    assert popover._portrait.preview is store.get("shiyi") and slider.isSliderDown()
    assert slider.value() == 165
    badges.assert_not_called()
    slider.setSliderDown(False)


@pytest.mark.parametrize("stale", ["generation", "form"])
def test_import_worker_cannot_autoplay_after_instance_changes(desktop, tmp_path, monkeypatch, qtbot, stale):
    app = desktop[0](AppSettings())
    pet = app.primary_instance
    library = UserMusicLibrary(tmp_path / "music")
    app.music._library = library
    source = tmp_path / "music.ogg"
    source.write_bytes(b"OggS")
    entered, release = Event(), Event()
    gui = get_ident()
    save = library.import_files

    def blocked(*args):
        entered.set()
        assert get_ident() != gui and release.wait(5)
        return save(*args)

    monkeypatch.setattr(library, "import_files", blocked)
    play = Mock()
    monkeypatch.setattr(app.music, "_start_track", play)
    command = MenuCommand("music_import", [source], instance_id=pet.instance_id)
    try:
        with qtbot.waitSignal(app.music.importFinished) as result:
            app.dispatch_menu(command)
            assert entered.wait(2)
            if stale == "generation":
                monkeypatch.setattr(pet, "generation", pet.generation + 1)
            else:
                monkeypatch.setattr(type(pet), "stable_form_id", property(lambda self: "other"))
            release.set()
        assert result.args[0] and result.args[1] is None
        play.assert_not_called()
    finally:
        release.set()


def test_music_import_accepts_legacy_controller(desktop, monkeypatch):
    app = desktop[0](AppSettings())
    pet = app.primary_instance
    legacy = SimpleNamespace(can_import_for=lambda **route: True, import_tracks=Mock())
    with monkeypatch.context() as patch:
        patch.setattr(app, "music", legacy)
        pet._import_music_command(MenuCommand("music_import", "example.ogg"))
    legacy.import_tracks.assert_called_once_with([Path("example.ogg")], instance_id=pet.instance_id,
                                                 generation=pet.generation)


def test_catalog_ready_at_start_and_latest_async_reload_wins(desktop, tmp_path, monkeypatch, qtbot):
    threads = []
    entered, release = Event(), Event()
    track = MusicTrackDefinition("first", "First", tmp_path / "first.ogg")

    def scan(*args, **kwargs):
        threads.append(get_ident())
        index = len(threads)
        if index == 2:
            entered.set()
            assert release.wait(5)
        return (replace(track, title=str(index)),)

    monkeypatch.setattr(music_pack, "load_available_music_library", scan)
    app = desktop[0](AppSettings())
    assert app.music.builtin_tracks[0].title == "1"
    published = []
    app.music.stateChanged.connect(lambda: published.append((app.music.builtin_tracks[0].title, get_ident())))
    try:
        app.music_packs.packInstalled.emit("first")
        assert entered.wait(2)
        change = PackFileChange(app.music_packs.music_packs_root / "first")
        app._release_pack_media(change)
        assert any(not barrier.is_set() for barrier in change.release_barriers)
        change.finished.set()
        app.music_packs.packRemoved.emit("first")
    finally:
        release.set()
    qtbot.waitUntil(lambda: app.music.builtin_tracks[0].title == "3")
    assert all(barrier.is_set() for barrier in change.release_barriers)
    assert get_ident() not in threads and published == [("3", get_ident())]


@pytest.mark.parametrize("newer", ["restore", "disable", "failure", "success", "rejected"])
def test_wallpaper_download_reserves_intent_before_io(desktop, monkeypatch, tmp_path, newer):
    app = desktop[0](AppSettings())
    sync = app.wallpaper_sync
    if newer == "disable":
        app.dispatch_menu(MenuCommand("wallpaper_sync_enabled", True))
    monkeypatch.setattr(app.wallpaper_catalog, "by_id", lambda _: object())
    saved = VerifiedWallpaper(tmp_path / "manual.png", "a" * 64)
    cancel = Mock(wraps=app.wallpapers.cancel_official)
    monkeypatch.setattr(app.wallpapers, "cancel_official", cancel)
    apply = Mock(return_value=True)
    monkeypatch.setattr(sync, "set_manual_wallpaper", apply)
    pending = []

    def download(asset, *, done):
        assert sync.is_manual_intent_current(sync._manual_generation)
        pending.append(done)
        return None if newer == "rejected" else "request"

    monkeypatch.setattr(app.wallpapers, "start_asset_download", download)
    app.dispatch_menu(MenuCommand("set_wallpaper_asset", "manual"))
    intent = sync._manual_generation
    if newer == "restore":
        app.dispatch_menu(MenuCommand("restore_wallpaper"))
    elif newer == "disable":
        app.dispatch_menu(MenuCommand("wallpaper_sync_enabled", False))
    pending[0](None if newer == "failure" else saved)
    if newer == "success":
        apply.assert_called_once_with(saved.path, saved.sha256, intent_id=intent)
    else:
        apply.assert_not_called()
        assert not sync.is_manual_intent_current(intent)
    assert cancel.called


def test_tuning_slider_submits_without_draining_writer(desktop, monkeypatch):
    app = desktop[0](AppSettings())
    page = app.ui.open_hub("full_settings").page
    slider = next(row.weight.slider for row in page.action_rows if row.weight)
    with monkeypatch.context() as patch:
        drain = Mock()
        submit = Mock(wraps=app._settings_writer.submit)
        patch.setattr(app._settings_writer, "drain", drain)
        patch.setattr(app._settings_writer, "submit", submit)
        slider.setSliderDown(True)
        slider.setValue((slider.value() + 1) % 101)
        slider.setSliderDown(False)
        submit.assert_called_once()
        drain.assert_not_called()
        flush = Mock()
        patch.setattr(app.tuning, "submit_deferred", None)
        patch.setattr(app.tuning, "flush", flush)
        slider.sliderReleased.emit()
        flush.assert_called_once()


@pytest.mark.parametrize("reason", ["removed", "missing", "next"])
def test_lost_form_music_reconciles_displaced_action_once(desktop, tmp_path, monkeypatch, reason):
    app = desktop[0](AppSettings())
    pet, music = app.primary_instance, app.music
    player = _PlaybackSignals()
    music._backend_factory = lambda _: (player, _FakeAudioOutput())
    music.configure(sound_enabled=True, form_music_mode="music_library")
    tracks = tuple(MusicTrackDefinition(key, key, tmp_path / f"{key}.ogg") for key in ("one", "two"))
    for track in tracks:
        track.file.write_bytes(b"OggS")
    music.set_builtin_tracks(tracks)
    form = pet.stable_form_id
    action = pet.timeline.action
    config = FormMusicDefinition(form, "Form", (), shuffle=False, use_builtin_library=True, trigger_actions=(action,))
    pack = MusicPackDefinition(tmp_path / "music.json", {form: config})
    music.sync_context(pet.pet_id, form, pack, instance_id=pet.instance_id, generation=pet.generation)
    assert music.playing and music.owner.kind == "form"
    app._settings = replace(app._settings, sound_enabled=True)
    audio_path = tmp_path / "action.wav"
    definition = replace(pet.catalog.definition(action), audio_path=audio_path)
    monkeypatch.setitem(pet.catalog._action_map, action, definition)
    play = Mock(return_value=None)
    monkeypatch.setattr(app.sfx_arbitrator, "play_sfx", play)
    pet._reconcile_action_audio(action, retiring_previous=True)
    assert pet._music_replaced_action == action
    play.assert_not_called()
    reconcile = Mock(wraps=pet._reconcile_action_audio)
    monkeypatch.setattr(pet, "_reconcile_action_audio", reconcile)
    if reason == "removed":
        music.set_builtin_tracks(())
    elif reason == "missing":
        music.suspend_pack_media(tmp_path, lambda _: False)
        music.current_track.file.unlink()
        music.resume_pack_media()
    else:
        player.on_play = Mock(side_effect=OSError("cannot open next track"))
        player.end()
    assert music.owner is None and pet._music_replaced_action is None
    reconcile.assert_called_once_with(action)
    play.assert_called_once()
    assert play.call_args.args[3] == audio_path


def test_chat_reads_one_metadata_snapshot(make_app, monkeypatch):
    page = make_app().ui.open_hub("chat").page
    lookup = Mock(return_value=(False, True))
    monkeypatch.setattr(page.store, "secret_status", lookup)
    monkeypatch.setattr(page.store, "has_secret", Mock(side_effect=AssertionError("duplicate lookup")))
    provider, origin = page._key_binding
    page._refresh_secret_status()
    lookup.assert_called_once_with(provider, origin=origin)
    assert "替换" in page.key_status.text()


def test_window_fallback_is_bound_to_the_instance_decode_session(desktop, monkeypatch, qtbot):
    app = desktop[0](AppSettings())
    pet = app.primary_instance
    pet.animation_timer.stop()
    window = pet.window
    session = pet._render_session
    entered, release = Event(), Event()
    reads = []
    frame = window.current_frame

    def read(source):
        reads.append((get_ident(), app.render_resources.current_session()))
        entered.set()
        assert release.wait(5)
        return source

    monkeypatch.setattr(window, "_canonical_surface_key", lambda _: None)
    monkeypatch.setattr(pet.catalog, "rehydrate_frame", read)
    try:
        window._request_fallback_surface(frame)
        assert entered.wait(2)
        pet._bind_render_revision(pet.pack_revision)
        assert window._surface_cache is pet._render_session.surface_cache
    finally:
        release.set()
    qtbot.waitUntil(lambda: not window._fallback_running)
    assert len(reads) == 1 and reads[0][0] != get_ident() and reads[0][1] is session
    assert window.current_frame is frame and window._render_session is not session


def test_display_and_hud_use_cached_profile_during_cold_probe(desktop, monkeypatch, qtbot):
    app = desktop[0](AppSettings())
    entered, release = Event(), Event()
    cached = replace(hardware._fallback_profile(), summary_label="cached profile")

    def probe():
        entered.set()
        assert release.wait(5)
        return replace(cached, summary_label="ready")

    monkeypatch.setattr(hardware, "_default_profile", cached)
    monkeypatch.setattr(hardware, "probe_hardware_capabilities", probe)
    try:
        page = app.ui.open_hub("display").page
        hud = app.ui.open_resource_hud()
        assert entered.wait(2)
        assert app.ui.shared_resource_sampler().sample(app).hw_summary == "cached profile"
        assert "cached profile" in page._res_video.text()
        assert hud.backend_badge.toolTip() == "cached profile"
    finally:
        release.set()
    qtbot.waitUntil(lambda: hud.backend_badge.toolTip() == "ready")


def test_failed_rollback_never_reopens_missing_media_or_locks_other_storage(desktop, tmp_path, qtbot):
    start, _, root = desktop
    target = _install_test_pet(root / "pets", "lost", "Lost")
    app = start(AppSettings(pet_id="lost"))
    change = PackFileChange(target)
    app._release_pack_media(change)
    target.rename(tmp_path / "preserved")
    change.finished.set()
    change.rolled_back = True  # An unverified rollback must lose to the final outcome.
    change.outcome = "recovery_required"
    app._pack_change_finished(change)
    app._restore_pack_changes({change})
    app._block_unresolved_install(target)
    assert not app._pack_changes and len(app._quarantined_changes) == 1
    assert app._pack_media_blocked(target / "pet.json") and not app.animation_timer.isActive()
    assert app._refresh_pets(notify=True)
    assert target in app._pack_recovery_pending and not app.animation_timer.isActive()
    with pytest.raises(ValueError, match="恢复"):
        app.switch_pack_storage(tmp_path / "unsafe", migrate_existing=True)
    with qtbot.waitSignal(app.storage_migration.migrationCompleted) as result:
        assert app.switch_pack_storage(tmp_path / "clean", migrate_existing=False)
    assert result.args[0] and app.catalog.pet_id == "shiyi"


def test_post_commit_retirement_retries_only_the_failed_directory(desktop, tmp_path, monkeypatch, qtbot):
    start, _, root = desktop
    target = _install_test_pet(root / "pets", "installed", "Original")
    stage = _install_test_pet(tmp_path / "stage", "installed", "Replacement")
    app = start(AppSettings())
    transaction = _swap(target, stage, app._voice_files)
    finish = PackSwapJournal.finish
    attempts = []

    def busy(journal, *args, **kwargs):
        attempts.append((journal.directory, get_ident()))
        if len(attempts) == 1:
            raise PermissionError("backup still in use")
        return finish(journal, *args, **kwargs)

    monkeypatch.setattr(PackSwapJournal, "finish", busy)
    app._verify_pack_install(app.pet_store, "installed", "standard", transaction)
    qtbot.waitUntil(lambda: target in app._pack_recovery_pending and not app._storage_downloads_active())
    assert transaction.committed and app._pack_media_blocked(target / "pet.json")
    assert not app._pack_changes
    app._check_storage_switch_available()
    assert app._refresh_pets(notify=False, changed_pet="shiyi")
    sibling = target.parent / (".install-neighbor-" + "f" * 32 + ".json")
    sibling.write_text("{}", encoding="utf-8")
    assert app._refresh_pets(notify=True)
    assert [path for path, _ in attempts] == [target, target]
    assert all(thread != get_ident() for _, thread in attempts)
    assert not app._pack_recovery_pending and not app._pack_media_blocked(target / "pet.json")
    assert not transaction._journal.path.exists() and sibling.is_file()
    assert app._pet_snapshot.by_id("installed").display_name == "Replacement"


def test_inaccessible_addon_keeps_weights_and_mutes_through_start_reload_and_save(desktop, monkeypatch):
    start, store, root = desktop
    overrides = PetOverrides(action_weights={"addonMove": 37}, muted_actions=frozenset({"addonVoice"}))
    store.pet_snapshot = PetRegistrySnapshot((), (), scan_complete=False)
    addon_dir = root / "addon-packs" / "shiyi"
    addon_dir.mkdir(parents=True)
    iterdir = Path.iterdir

    def blocked(path):
        if path == addon_dir:
            raise PermissionError("addon in use")
        return iterdir(path)

    with monkeypatch.context() as patch:
        patch.setattr(Path, "iterdir", blocked)
        app = start(AppSettings(pet_overrides={"shiyi": overrides}))
        assert app._pet_snapshot.incomplete_addon_pet_ids == {"shiyi"}
        assert app.settings.overrides_for("shiyi") == overrides
        app.tuning.edit("shiyi", action_weights={"waving": 12})
        assert app._refresh_pets(notify=True)
        saved = store.load().overrides_for("shiyi")
        assert saved.action_weights["addonMove"] == 37 and saved.muted_actions == overrides.muted_actions
    assert app._refresh_pets(notify=True)
    assert "addonMove" not in store.load().overrides_for("shiyi").action_weights


def test_inactive_tier_keeps_runtime_but_suspended_selection_is_rebound(desktop):
    start, _, root = desktop
    active = _install_test_pet(root / "pets", "petA", "Standard")
    app = start(AppSettings(pet_id="petA"))
    pet = app.primary_instance
    before = pet.catalog, pet.generation, pet.timeline, pet._render_session
    inactive = _install_test_pet(root / "hd-packs", "petA", "HD")
    assert app._refresh_pets(notify=False, changed_pet="petA", installed_pack=inactive, validate_all=False)
    assert (pet.catalog, pet.generation, pet.timeline, pet._render_session) == before
    change = PackFileChange(active)
    app._release_pack_media(change)
    change.finished.set()
    assert app._refresh_pets(notify=False, changed_pet="petA", validate_all=False)
    assert pet.generation == before[1] + 1 and pet._render_session is not before[3]


def test_unspawned_install_reuses_scanned_catalog_but_rechecks_stamps(desktop, monkeypatch):
    start, _, root = desktop
    app = start(AppSettings())
    installed = _install_test_pet(root / "pets", "unspawned", "Installed")
    load = Mock(wraps=app._catalog_loader)
    monkeypatch.setattr(app, "_catalog_loader", load)
    assert app._refresh_pets(notify=False, changed_pet="unspawned", installed_pack=installed, validate_all=False)
    load.assert_not_called()
    snapshot, _, catalog = app._scan_pets("unspawned")
    plan = SimpleNamespace(snapshot=snapshot, targets=(), settings=app.settings)
    with (installed / "pet.json").open("a", encoding="utf-8") as stream:
        stream.write(" ")
    app._validate_installed_pack(plan, installed, "unspawned", scanned_catalog=catalog)
    load.assert_called_once()


def test_startup_cleanup_runs_after_recovery_and_skips_unresolved_roots(desktop, monkeypatch):
    start, store, root = desktop
    store.path = root / "settings.ini"
    root.mkdir(parents=True, exist_ok=True)
    original = host.cleanup_previous_packs
    calls = []
    entered, release, finished = Event(), Event(), Event()
    gui = get_ident()

    def recover(directory, **kwargs):
        if directory == root / "hd-packs":
            return frozenset({directory / "blocked"})
        return original(directory, **kwargs)

    def cleanup(directory, **kwargs):
        calls.append((get_ident(), directory, kwargs))
        entered.set()
        if get_ident() != gui:
            release.wait(5)
        finished.set()

    monkeypatch.setattr(host, "cleanup_previous_packs", recover)
    monkeypatch.setattr(host, "cleanup_update_artifacts", cleanup)
    try:
        app = start(AppSettings())
        assert entered.wait(2) and not finished.is_set()
        thread, directory, options = calls[0]
        assert thread != gui and directory == app._local_data_dir / "updates"
        assert options["hd_packs_dir"] is None and options["user_pets_dir"] == root / "pets"
    finally:
        release.set()
    assert finished.wait(2)


def test_nested_selection_coalesces_latest_and_keeps_transaction_guard(desktop, monkeypatch):
    app = desktop[0](AppSettings())
    ui = app.ui
    first = MenuCommand("pet", "other")
    last = MenuCommand("pack_tier_mode", "uhd", "shiyi")
    seen = []

    def nested():
        ui.run(MenuCommand("hd_pack_mode", True, "shiyi"))
        ui.run(last)
        ui.run(MenuCommand("store_remove_pet", target="shiyi"))
        ui.run(MenuCommand("quit"))

    def dispatch(command):
        seen.append(command)
        if command == first:
            QTimer.singleShot(0, nested)
            app.qapp.processEvents()
            assert seen == [first]

    monkeypatch.setattr(app, "dispatch_menu", dispatch)
    ui.run(first)
    assert seen == [first, last] and not ui.in_command
    assert ui._pending_selection is None

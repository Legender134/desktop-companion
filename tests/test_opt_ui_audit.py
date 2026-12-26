"""Wave 1D UI regressions. Count work and preserve live Qt objects, independent of wall time."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from pathlib import Path
from threading import Event, get_ident
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, Qt
from PySide6.QtGui import QActionGroup, QImage
from PySide6.QtWidgets import QListWidget

from shiyi_desktop_pet import hardware_capabilities
from shiyi_desktop_pet.ai_conversation import ConversationSnapshot
from shiyi_desktop_pet.llm_provider import ChatMessage
from shiyi_desktop_pet.menu_controller import MenuCommand, MenuController, _DetailMenu
from shiyi_desktop_pet.music_pack import FormMusicDefinition, MusicTrackDefinition
from shiyi_desktop_pet.pet_store_service import CloudPetEntry, PetStoreTaskState, _preview_fingerprint
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.ui import coordinator, theme
from shiyi_desktop_pet.ui.hub_pages import ActionsPage, GalleryPage
from shiyi_desktop_pet.ui.previews import (
    PetPreviewStore, _PreviewSource, _file_stamp, prepare_pending_preview, prepare_preview,
)
from shiyi_desktop_pet.ui.state import UIState
from shiyi_desktop_pet.ui.tuning_widgets import _ActionRow, _AudioButton
from shiyi_desktop_pet.ui.widgets import PetChoiceButton
from shiyi_desktop_pet.update_service import ReleaseManifest
from test_ui_surfaces import button, library, make_app, quick


@pytest.fixture
def desktop(make_app):
    def build(*args, **kwargs):
        app = make_app(*args, **kwargs)
        app._auto_check_updates = False
        return app
    return build


def _image():
    image = QImage(97, 213, QImage.Format.Format_ARGB32)
    image.fill(Qt.GlobalColor.red)
    return image


def _spy(monkeypatch, obj, name):
    spy = Mock(wraps=getattr(obj, name))
    monkeypatch.setattr(obj, name, spy)
    return spy


def test_cloud_portraits_touch_only_changed_cards_and_exhibit(desktop, monkeypatch, qapp):
    app = desktop()
    store = app.pet_store
    store.catalog = tuple(CloudPetEntry(f"cloud{n}", f"Cloud {n}") for n in range(12))
    hub = app.ui.open_hub()
    hub.browse("cloud0")
    page = hub.page
    qapp.processEvents()
    bar = hub.scroll.verticalScrollBar()
    bar.setValue(bar.maximum())
    position = bar.value()
    assert position > 0
    cards = page.findChildren(PetChoiceButton)
    changes = [_spy(monkeypatch, card, "set_preview") for card in cards]
    exhibit = _spy(monkeypatch, page._exhibit_plate, "set_preview")
    badges = _spy(monkeypatch, hub, "update_update_badge")
    preview = prepare_preview("cloud", _image())
    for entry in store.catalog:
        store._on_preview_finished(entry.pet_id, _preview_fingerprint(entry), preview)
        qapp.processEvents()
        assert hub.page is page and page.findChildren(PetChoiceButton) == cards
        assert button(page, "cloudPet_" + entry.pet_id).preview is preview
        assert bar.value() == position
    assert sum(spy.call_count for spy in changes) == 12
    exhibit.assert_called_once_with(preview)
    badges.assert_not_called()
    store.tasks["cloud0"] = PetStoreTaskState(phase="downloading", tier="standard")
    store.stateChanged.emit()
    assert hub.page is not page and button(hub.page, "cloudPet_cloud0").status == "下载中…"


def test_updater_bytes_skip_all_pack_work_and_keep_transitions(desktop, monkeypatch):
    app = desktop()
    hub = app.ui.open_hub("updates_feedback")
    page, updater = hub.page, app.updater
    updater._set_snapshot(replace(updater.snapshot, phase="downloading", release=ReleaseManifest("99.0.0")))
    scans = [_spy(monkeypatch, obj, method) for obj, method in (
        (hub, "update_update_badge"), (app.pet_store, "_installed_path"), (app.hd_packs, "is_installed"),
        (page, "_sync_hd_packs_section"), (page, "_sync_addon_packs_section"),
        (page, "_sync_music_packs_section"), (page, "_sync_feedback_section"),
    )]
    for done in range(1, 11):
        updater._set_snapshot(replace(updater.snapshot, bytes_downloaded=done, bytes_total=10,
                                      message=f"downloading {done}"))
        assert page.download_progress.value() == 10 * done
    assert not any(spy.call_count for spy in scans)
    app.feedback_client.stateChanged.emit()
    assert scans[-1].call_count == 1
    updater._set_snapshot(replace(updater.snapshot, phase="ready"))
    assert page.install_btn.isEnabled() and scans[0].call_count == 2


def test_targeted_preview_and_forced_refresh_keep_active_scale(desktop, library, monkeypatch):
    # A custom pet may also acquire a new accent when its first preview arrives.
    monkeypatch.delitem(theme.PET_ACCENTS, "shiyi")
    previews = PetPreviewStore()
    app = desktop(snapshot=replace(library, previews=previews))
    hub = app.ui.open_hub()
    page = hub.page
    popover = quick(app)
    control = popover._scale_control
    control.slider.setSliderDown(True)
    control.slider.setSliderPosition(181)
    previews.capture("shiyi", _image())
    previews.capture("songyu", _image())
    untouched = button(page, "pet_songyu").preview
    app.ui.notify_preview_ready("shiyi")
    current = previews.get("shiyi")
    assert button(page, "pet_shiyi").preview is page._exhibit_plate.preview is current
    assert hub._rail_portrait.preview is popover._portrait.preview is current
    assert button(popover, "pet_shiyi").preview is current
    assert button(page, "pet_songyu").preview is untouched
    assert page.sync() and button(page, "pet_songyu").preview is previews.get("songyu")
    app.ui.refresh(force=True)
    assert popover._scale_control is control and control.slider.isSliderDown()
    assert control.slider.value() == app.window.scale_percent == 181
    control.slider.setSliderDown(False)
    assert app.settings.scale_percent == 181
    app.ui.refresh_previews(["songyu"])
    assert button(popover, "pet_songyu").preview is previews.get("songyu")


def test_worker_prepares_detached_png_and_store_rejects_stale_results(tmp_path, qapp):
    source = tmp_path / "source"
    source.write_bytes(b"initial")
    stamp = _file_stamp(source)
    meta = _PreviewSource("shiyi", source, source, (0, 1), stamp, stamp)
    store = PetPreviewStore(tmp_path / "cache")
    store.prepare(meta, _image)
    pending = store.next_pending()
    image = pending.load_icon()
    with ThreadPoolExecutor(max_workers=1) as pool:
        prepared = pool.submit(prepare_pending_preview, pending, image).result()
    assert prepared.png.startswith(b"\x89PNG")
    assert not pending.cache_path.exists() and store.get("shiyi") is None
    store.finish_pending(pending, prepared)
    assert store.get("shiyi") == prepare_preview("shiyi", image)
    assert pending.cache_path.read_bytes() == prepared.png
    warm = PetPreviewStore(tmp_path / "cache")
    warm.prepare(meta, _image)
    assert not warm.has_pending and warm.get("shiyi") is not None
    stale = PetPreviewStore(tmp_path / "second")
    stale.prepare(meta, _image)
    job = stale.next_pending()
    source.write_bytes(b"updated manifest")
    stale.finish_pending(job, prepare_pending_preview(job, image))
    assert not stale.has_pending and stale.get("shiyi") is None and not job.cache_path.exists()


@pytest.mark.parametrize("target, cls_expected", [("actions", ActionsPage), ("gallery", GalleryPage)])
def test_direct_open_and_initial_catalog_coalescing(desktop, monkeypatch, qapp, target, cls_expected):
    app = desktop()
    app._auto_check_updates = True
    starts, pages = [], []
    for controller in (app.pet_store, app.hd_packs, app.music_packs, app.addon_packs):
        def refresh(*, silent, ctrl=controller):
            starts.append(ctrl)
            if ctrl is app.pet_store:
                ctrl.catalog_loading = True
            ctrl.stateChanged.emit()
        monkeypatch.setattr(controller, "refresh_catalog", refresh)
    for cls in (GalleryPage, ActionsPage):
        def init(page, hub, original=cls.__init__):
            pages.append(type(page))
            original(page, hub)
        monkeypatch.setattr(cls, "__init__", init)
    hub = app.ui.open_hub(target)
    assert not starts and pages == [cls_expected]
    badges = _spy(monkeypatch, hub, "update_update_badge")
    qapp.processEvents()
    qapp.processEvents()
    assert len(starts) == 4 and pages == [cls_expected]
    badges.assert_called_once()


def test_drag_coalesces_rows_and_flushes_release(desktop, monkeypatch):
    app = desktop("ziling")
    page = app.ui.open_hub("full_settings").page
    item = next(row for row in page.action_rows if row.weight)
    slider = item.weight.slider
    rows, audio = [], []
    for cls, calls in ((_ActionRow, rows), (_AudioButton, audio)):
        def sync(widget, *args, original=cls.sync, calls=calls):
            calls.append(widget)
            return original(widget, *args)
        monkeypatch.setattr(cls, "sync", sync)
    filters = _spy(monkeypatch, page, "_update_filters")
    picker = _spy(monkeypatch, page, "_sync_target_picker")
    slider.setSliderDown(True)
    start = slider.value()
    for n in range(1, 11):
        slider.setValue((start + n) % 101)
        page.sync()
    assert not rows and page._sync_timer.isActive()
    slider.setSliderDown(False)
    assert item in rows and len(rows) < len(page.action_rows)
    assert len(rows) == len(set(rows)) and not audio
    assert not page._sync_timer.isActive()
    picker.assert_not_called()
    filters.assert_not_called()
    rows.clear()
    item.weight.spin.setValue(start)
    assert item in rows and slider.value() == start
    assert not audio


def test_reset_and_batch_confirmation_scope_survives_only_harmless_rebuilds(desktop):
    app = desktop("ziling")
    hub = app.ui.open_hub("full_settings")
    for pet in ("ziling", "songyu"):
        hub.page.choose_target(pet)
        row = next(row for row in hub.page.action_rows if row.weight)
        row.weight.spin.setValue((row.weight.spin.value() + 1) % 101)
    hub.page.reset_pet_button.click()
    hub.page.choose_target("ziling")
    hub.page.reset_pet_button.click()
    assert app.tuning.overrides("ziling").count and hub.page.reset_pet_button.property("armed")
    hub.show_page("full_settings", force_rebuild=True)
    assert hub.page.reset_pet_button.property("armed")
    hub.page.batch_buttons["weights"].click()
    hub.page.search.setText(next(row.entry.label for row in hub.page.action_rows if row.weight))
    assert not hub.page.batch_buttons["weights"].property("armed")


def test_chat_confirmation_scopes_and_incremental_history(desktop, monkeypatch):
    app = desktop(ai_enabled=True)
    page = app.ui.open_hub("chat").page
    messages = (ChatMessage("user", "old"), ChatMessage("assistant", "reply"), ChatMessage("user", "new"))
    snap = ConversationSnapshot(messages=messages, busy=True, request_id=7)
    monkeypatch.setattr(page.service, "snapshot", lambda _: snap)
    page._sync_conversation()
    target = page.target.currentText()
    rendered = _spy(monkeypatch, page, "_update_transcript")
    validate = _spy(monkeypatch, page, "_draft_values")
    for suffix in ("one", " two", "🦊", "\nend"):
        snap = replace(snap, partial_text=snap.partial_text + suffix)
        page._sync_conversation()
        expected = f"\n\n{target}：one" if suffix == "one" else suffix
        rendered.assert_called_with(expected, append=True)
    validate.assert_not_called()
    assert page.transcript.toPlainText().endswith(f"{target}：one two🦊\nend")
    snap = replace(snap, partial_text="rewrite", request_id=8)
    page._sync_conversation()
    assert "one two" not in page.transcript.toPlainText()
    clear = _spy(monkeypatch, page.service, "clear_history")
    reset = _spy(monkeypatch, app, "save_ai_persona")
    page.clear.click()
    page.select_pet("songyu")
    page.clear.click()
    clear.assert_not_called()
    monkeypatch.setattr(page.service, "credential_generation", lambda _: 1)
    page.service.scopeChanged.emit()
    page.clear.click()
    clear.assert_not_called()
    button(page, "chatResetPersona").click()
    page.select_pet("shiyi")
    button(page, "chatResetPersona").click()
    reset.assert_not_called()


def test_endpoint_lookup_debounces_and_cancels_invalid_input(desktop, monkeypatch, qtbot):
    page = desktop().ui.open_hub("chat").page
    calls = Mock(return_value=(True, False))
    monkeypatch.setattr(page.store, "secret_status", calls)
    for i in range(10):
        page.base_url.setText(f"https://server{i}.example/v1")
    calls.assert_not_called()
    qtbot.waitUntil(lambda: not page._secret_timer.isActive())
    calls.assert_called_once_with(page.provider.currentData(), origin="https://server9.example")
    page.base_url.setText("https://another.example/v1")
    page.base_url.clear()
    assert not page._secret_timer.isActive() and calls.call_count == 1


def test_shared_sampling_never_waits_for_capabilities_and_theme_does_not_resample(
    desktop, monkeypatch, qtbot,
):
    app = desktop(ui_theme="light")
    ui = app.ui
    main_thread = get_ident()
    probe_threads = []
    release = Event()

    def probe():
        probe_threads.append(get_ident())
        if get_ident() != main_thread:
            release.wait(10)
        return type("Profile", (), {"summary_label": "ready"})()

    monkeypatch.setattr(hardware_capabilities, "probe_hardware_capabilities", probe)
    now = [10.]
    monkeypatch.setattr(coordinator, "monotonic", lambda: now[0])
    assert ui._resource_timer.interval() == 1000
    ui._resource_timer.setInterval(60_000)  # Advance ticks explicitly, even on a busy CI host.
    sampler = ui.shared_resource_sampler()
    samples = _spy(monkeypatch, sampler, "sample")
    try:
        hub = ui.open_hub("display")
        pop = quick(app)
        hud = ui.open_resource_hud()
        assert hud._timer is pop._resource_timer is hub.page._resource_timer
        samples.assert_called_once_with(app, include_capabilities=False)
        app.dispatch_menu(MenuCommand("ui_theme", "dark"))
        assert hud.theme.dark and samples.call_count == 1
        assert main_thread not in probe_threads
        ui.close_popover()
    finally:
        release.set()
    qtbot.waitUntil(lambda: hud.backend_badge.toolTip() == "ready")
    assert "ready" in hub.page._res_video.text()
    assert samples.call_count == 1
    now[0] += 1
    ui._resource_timer.timeout.emit()
    assert samples.call_count == 2
    hub.hide()
    assert ui._resource_timer.isActive()
    hud.hide()
    assert not ui._resource_timer.isActive()
    now[0] += 1
    ui._resource_timer.timeout.emit()
    assert samples.call_count == 2


def test_playback_keeps_playlist_and_scroll(desktop, monkeypatch, qapp):
    app = desktop("songyu")
    tracks = tuple(MusicTrackDefinition(str(n), f"Track {n}", Path("unused.wav")) for n in range(24))
    music = app.music
    monkeypatch.setattr(music, "_config", FormMusicDefinition("default", "Library", tracks))
    monkeypatch.setattr(music, "_tracks", tracks)
    monkeypatch.setattr(music, "_current", tracks[0])
    monkeypatch.setattr(music, "_backend_playing", True)
    lookups = _spy(monkeypatch, app.music_packs, "all_known_entries")
    page = app.ui.open_hub("actions").page
    lookups.assert_called_once()
    qapp.processEvents()
    playlist = page.findChild(QListWidget, "musicTrackList")
    bar = playlist.verticalScrollBar()
    bar.setValue(bar.maximum())
    position = bar.value()
    assert position > 0
    for paused, index in ((True, 0), (False, 0), (False, 1)):
        music._paused = paused
        music._current = tracks[index]
        app.ui.refresh()
        qapp.processEvents()
        assert page.findChild(QListWidget, "musicTrackList") is playlist
        assert bar.value() == position and playlist.currentRow() == index
        assert not playlist.item(index).icon().isNull()
        assert button(page, "hubMusicToggle").text() == ("继续播放" if paused else "暂停播放")
        assert tracks[index].title in page._music_label.text()
    assert playlist.item(0).icon().isNull()
    music._current = None
    music._backend_playing = False
    app.ui.refresh()
    assert playlist.currentRow() == -1 and bar.value() == position
    lookups.assert_called_once()


def test_details_toggle_and_compact_loop_semantics(desktop, monkeypatch):
    app = desktop(menu_details_enabled=False)
    page = app.ui.open_hub("actions").page
    for expected in (True, False, True, False):
        button(page, "actionDetails").click()
        assert app.settings.menu_details_enabled is expected
    catalog = page.state.catalog
    spec = catalog.spec(page.hub.selected_action)
    for loops, text in ((None, "循环播放"), (1, "单次播放"), (3, "播放 3 次")):
        monkeypatch.setattr(catalog, "spec", lambda _: replace(spec, loops=loops))
        page._select(page.action_list.currentRow())
        assert text in page.detail.text()


def test_voice_volume_flush_on_navigation_hide_and_close(desktop):
    app = desktop("songyu")
    hub = app.ui.open_hub("behavior")
    for value, leave in ((37, lambda: hub.show_page("actions")), (44, hub.hide), (51, hub.close)):
        hub.show()
        hub.show_page("behavior")
        page = hub.page
        page._voice_slider.setValue(value)
        assert page._voice_debounce.isActive()
        leave()
        assert app.settings.voice_volume == value / 100 and not page._voice_debounce.isActive()


def test_voice_volume_flush_precedes_command_that_retires_page(desktop):
    app = desktop("songyu", ui_theme="light")
    hub = app.ui.open_hub("behavior")
    old = hub.page
    old._voice_slider.setValue(36)
    hub.run(MenuCommand("ui_theme", "dark"))
    assert hub.page is not old
    assert app.settings.voice_volume == 0.36 and hub.page._voice_slider.value() == 36


def test_hint_height_and_theme_work_are_bounded(desktop, monkeypatch):
    app = desktop(menu_details_enabled=True, ui_theme="light")
    pop = quick(app)
    prior = UIState.theme
    calls = []

    def resolve(state, pet_id=None):
        calls.append(pet_id)
        return prior(state, pet_id)

    monkeypatch.setattr(UIState, "theme", resolve)
    pop.refresh(force=True)
    assert calls == [None]
    pop._hint("size", "single line")
    resize = _spy(monkeypatch, pop, "_resize_to_contents")
    for i in range(10):
        pop._hint(str(i), f"scale {i}")
    assert pop.whisper.summary.text() == "9"
    resize.assert_not_called()
    pop._hint("long", "line\n" * 8)
    resize.assert_called_once()
    assert theme.make_theme("light", "custom", "default") is theme.make_theme("light", "custom", "default")
    assert theme.make_theme("light", "custom", "default") != theme.make_theme("dark", "custom", "default")


def test_storage_tracks_overlapping_download_and_migration(desktop):
    app = desktop()
    page = app.ui.open_hub("display").page
    migration = app.storage_migration
    for controller in (app.pet_store, app.hd_packs, app.music_packs, app.addon_packs):
        controller._cancels["test"] = Event()
        controller.stateChanged.emit()
        assert not page.storage_change_btn.isEnabled()
        migration.state = replace(migration.state, phase="copying")
        migration.stateChanged.emit()
        controller._cancels.clear()
        controller.stateChanged.emit()
        assert not page.storage_change_btn.isEnabled()
        migration.state = replace(migration.state, phase="done")
        migration.stateChanged.emit()
        assert page.storage_change_btn.isEnabled()


def test_menu_rebuild_keeps_child_counts_constant(qtbot):
    controller = MenuController(AppSettings, lambda: False, lambda _: None)
    menu = controller.create_menu()
    qtbot.addWidget(menu)

    def counts():
        return len(menu.findChildren(_DetailMenu)), len(menu.findChildren(QActionGroup))

    expected = counts()
    assert all(expected)
    for _ in range(101):
        controller.refresh(menu)
        assert counts() == expected
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    assert counts() == expected

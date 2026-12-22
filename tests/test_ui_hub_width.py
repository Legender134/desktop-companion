"""Geometry regressions for long but valid metadata at the Hub's minimum size."""

from dataclasses import replace
from pathlib import Path

import pytest
from PySide6.QtCore import QRect, QSize, Qt
from PySide6.QtWidgets import QComboBox, QLabel, QLineEdit

from shiyi_desktop_pet.modular_pack_service import AddonPackEntry, MusicPackEntry
from shiyi_desktop_pet.music_pack import FormMusicDefinition, MusicTrackDefinition
from shiyi_desktop_pet.pet_store_service import CloudPackVariant, CloudPetEntry
from test_ui_surfaces import button, library, make_app, quick


def _minimum_hub(app, page, qapp):
    app._auto_check_updates = False
    hub = app.ui.open_hub(page)
    hub.resize(700, 480)
    qapp.processEvents()
    assert hub.size() == QSize(700, 480)
    assert hub.scroll.horizontalScrollBar().maximum() == 0
    assert hub.page.width() <= hub.scroll.viewport().width()
    return hub


def _assert_reachable(hub, widget, qapp):
    assert widget is not None and widget.isVisibleTo(hub)
    center = widget.mapTo(hub.page, widget.rect().center())
    hub.scroll.ensureVisible(center.x(), center.y(), 3, widget.height() // 2 + 3)
    qapp.processEvents()
    viewport = hub.scroll.viewport()
    mapped = QRect(widget.mapTo(viewport, widget.rect().topLeft()), widget.size())
    assert not mapped.isEmpty() and viewport.rect().contains(mapped), (widget.objectName(), mapped)


@pytest.fixture(params=[("shiyi", 64), ("ziling", 80)], ids=["single-form-64", "multi-form-80"])
def long_pet_name(request, make_app, library):
    pet_id, length = request.param
    name = ("青山明月云海星河" * 10)[:length]
    pets = tuple(replace(pet, display_name=name) if pet.pet_id == pet_id else pet for pet in library.pets)
    app = make_app(pet_id, snapshot=replace(library, pets=pets))
    assert app.catalog.display_name == name
    return app, pet_id, name


def test_ui_fix_long_role_name_keeps_display_controls_reachable(long_pet_name, qapp):
    app, _, name = long_pet_name
    hub = _minimum_hub(app, "display", qapp)
    page = hub.page
    for key in ("scale_200", "scale_300", "ui_theme_system", "ui_theme_dark", "ui_theme_light",
                "startup_enabled", "menu_details_enabled", "bindWallpaper_pet", "bindWallpaper_form"):
        _assert_reachable(hub, button(page, key), qapp)
    assert name in button(page, "bindWallpaper_pet").toolTip()

    owners = next(widget for widget in page.findChildren(QComboBox) if widget.accessibleName() == "跟随的灵伴实例")
    owners.setCurrentIndex(owners.findData(app.primary_instance.instance_id))
    _assert_reachable(hub, owners, qapp)
    assert name in owners.currentText() and name in owners.toolTip()
    dimensions = next(item for item in page.findChildren(QLabel) if item.text().startswith(f"{name} ·"))
    _assert_reachable(hub, dimensions, qapp)
    assert name in dimensions.toolTip()
    hub.show_page("updates_feedback")
    qapp.processEvents()
    _assert_reachable(hub, button(hub.page, "notices"), qapp)
    about = next(item for item in hub.page.about_card.findChildren(QLabel) if item.text() == name)
    _assert_reachable(hub, about, qapp)
    assert name in about.toolTip()


def test_ui_fix_long_role_name_keeps_tuning_controls_reachable(long_pet_name, qapp):
    app, pet_id, name = long_pet_name
    hub = _minimum_hub(app, "full_settings", qapp)
    page = hub.page
    assert page.target_id == pet_id
    assert page.single_form.isVisible() == (pet_id == "shiyi")
    titled = [page.pet_name, page.target_buttons[pet_id]]
    if page.single_form.isVisible():
        titled.append(page.single_form)
    else:
        _assert_reachable(hub, page.form_filter, qapp)
        for key in ("tuningRotation_auto", "tuningEqualizeForms"):
            _assert_reachable(hub, button(page, key), qapp)
    for title in titled:
        _assert_reachable(hub, title, qapp)
        assert name in title.text() and name in title.toolTip()
    for picker in page.target_buttons.values():
        _assert_reachable(hub, picker, qapp)
    weight = next(item.weight.spin for item in page.action_rows if item.weight is not None)
    weight.setValue((weight.value() + 1) % 101)
    assert page.reset_pet_button.isEnabled() and page.batch_buttons["defaults"].isEnabled()
    for key in ("tuningResetPet", "tuningFilter_all", "tuningFilter_custom", "tuningBatch_defaults"):
        _assert_reachable(hub, button(page, key), qapp)
    _assert_reachable(hub, page.search, qapp)
    for item in (page.action_rows[0], page.action_rows[-1]):
        _assert_reachable(hub, item.preview, qapp)
        assert item.preview.isEnabled()


def test_ui_fix_whisper_tooltip_displays_dynamic_markup_literally(make_app):
    panel = quick(make_app())
    markup = "<b>青山</b>"
    panel.whisper.set_hint(markup, "说明")
    assert panel.whisper.summary.text() == markup
    tooltip = panel.whisper.summary.toolTip()
    assert "&lt;b&gt;青山&lt;/b&gt;" in tooltip and markup not in tooltip


def test_ui_r21_long_track_keeps_music_controls_reachable(make_app, monkeypatch, qapp):
    app = make_app("songyu")
    title = "<b>新编古筝曲</b>" * 45
    track = MusicTrackDefinition("width-test", title, Path("unused.wav"), artist="演奏者" * 30)
    music = app.music
    monkeypatch.setattr(music, "_config", FormMusicDefinition("default", "凡人音乐", (track,)))
    monkeypatch.setattr(music, "_tracks", (track,))
    monkeypatch.setattr(music, "_current", track)
    monkeypatch.setattr(music, "_backend_playing", True)
    hub = _minimum_hub(app, "actions", qapp)
    now_playing = hub.page.findChild(QLabel, "hubMusicNowPlaying")
    assert title in now_playing.text() and now_playing.textFormat() == Qt.TextFormat.PlainText
    assert "&lt;b&gt;" in now_playing.toolTip() and "<b>" not in now_playing.toolTip()
    assert now_playing.fontMetrics().horizontalAdvance(now_playing.text()) > now_playing.width()
    assert any(item.text() == "凡人音乐" for item in hub.page.findChildren(QLabel))
    for name in ("hubMusicToggle", "hubMusicNext", "hubMusicImport", "musicTrack_width-test"):
        _assert_reachable(hub, button(hub.page, name), qapp)


def test_ui_r21_long_address_is_copyable_and_keeps_chat_controls_reachable(make_app, library, qapp):
    pet_name = "十一的完整显示名称" * 12
    pets = tuple(replace(pet, display_name=pet_name) if pet.pet_id == "shiyi" else pet for pet in library.pets)
    app = make_app(snapshot=replace(library, pets=pets))
    base = "https://provider.example/v1/" + "x" * 1340
    app.save_ai_settings(ai_enabled=True, ai_provider_id="custom", ai_base_url=base, ai_model="fixture")
    hub = _minimum_hub(app, "chat", qapp)
    assert hub.page.target.currentText() == pet_name
    button(hub.page, "chatServiceToggle").click()
    qapp.processEvents()
    for name in ("chatActiveDestination", "chatDraftDestination"):
        line = hub.page.findChild(QLineEdit, name)
        _assert_reachable(hub, line, qapp)
        assert line.isReadOnly()
        line.selectAll()
        assert line.selectedText().endswith(f"{base}/chat/completions")
    for name in ("chatSend", "chatClearHistory", "chatSaveConfig", "chatClearKey"):
        _assert_reachable(hub, button(hub.page, name), qapp)


def test_ui_r21_long_pack_specs_and_multiple_update_tags_fit(make_app, monkeypatch, qapp):
    app = make_app("ziling")
    store = app.pet_store
    pid = "ziling"
    name = "<b>云端灵伴资源</b>" * 25
    variants = {tier: CloudPackVariant(tier, size_bytes=3_000_000_000)
                for tier in ("standard", "hd", "uhd")}
    store.catalog = (CloudPetEntry(pid, name, variants=variants),)
    monkeypatch.setattr(store, "is_installed", lambda pet_id, tier: pet_id == pid)
    monkeypatch.setattr(store, "has_update", lambda pet_id, tier: pet_id == pid)
    monkeypatch.setattr(store, "installed_size_bytes", lambda pet_id, tier: 3_000_000_000)

    addon = AddonPackEntry(pid, "wide", name, "ultimate", "2.0.0", "detail" * 65,
                           "wide.zip", "https://provider.example/wide.zip", "a" * 64,
                           4_000_000_000, action_count=120, resolution="19200x10800" * 32)
    music = MusicPackEntry("fixture-music", name, "2.0.0", "曲库更新" * 75, 128,
                           "music.zip", "https://provider.example/music.zip", "b" * 64, 3_000_000_000)
    for controller, entry in ((app.addon_packs, addon), (app.music_packs, music)):
        monkeypatch.setattr(controller, "all_known_entries", lambda item=entry: (item,))
        monkeypatch.setattr(controller, "is_installed", lambda *keys: True)
        monkeypatch.setattr(controller, "has_update", lambda item: True)

    hub = _minimum_hub(app, "updates_feedback", qapp)
    updates = hub.page
    names = ("petPackStatus_ziling", "updatesStandardUpdateTag_ziling", "updatesHdUpdateTag_ziling",
             "updatesUhdUpdateTag_ziling", "addonPackStatus_ziling_wide", "musicPackStatus_fixture-music")
    for object_name in names:
        tag = updates.findChild(QLabel, object_name)
        _assert_reachable(hub, tag, qapp)
        assert tag.width() >= tag.minimumSizeHint().width()
    for object_name, expected in (("addonPackSpecs_ziling_wide", addon.resolution),
                                  ("musicPackSpecs_fixture-music", "128 首曲目")):
        info = updates.findChild(QLabel, object_name)
        _assert_reachable(hub, info, qapp)
        assert expected in info.accessibleName()
        assert info.textFormat() == Qt.TextFormat.PlainText
        assert info.height() >= info.heightForWidth(info.width())
    for object_name in ("updatesUhdUpdate_ziling", "addonPackUpdate_ziling_wide", "musicPackUpdate_fixture-music"):
        _assert_reachable(hub, button(updates, object_name), qapp)
    assert any(title.text() == name and title.textFormat() == Qt.TextFormat.PlainText
               for title in updates.findChildren(QLabel))

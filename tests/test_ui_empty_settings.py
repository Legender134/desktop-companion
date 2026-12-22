"""Regressions for an unavailable tuning target and the batch edit scope."""

from PySide6.QtWidgets import QLabel

from app_support import _controller
from shiyi_desktop_pet.pet_registry import PetRegistrySnapshot
from shiyi_desktop_pet.settings import AppSettings
from test_ui_surfaces import PublishedRegistry, button, collect_qt, library, make_app


def _assert_empty(page):
    assert page.catalog is None and page.target_id is None
    assert not page.target_buttons and page.target_picker.isHidden()
    assert not page.action_rows and not page._visible_rows and not page.form_rows
    assert page.matrix_header is None and page.form_guard is None
    assert not page.form_filter.count() and not page.search.text()
    assert not page.form_filter.isEnabled() and not page.search.isEnabled()
    assert not page.reset_pet_button.isEnabled() and not page.voice_link.isVisible()
    assert all(not control.isEnabled() for control in page.batch_buttons.values())
    assert page.empty_target.isVisible()
    assert page.empty_target.findChild(QLabel).text() == "暂无可配置的灵伴，请先前往灵伴馆安装资源"


def test_ui_r01_open_empty_library_and_ignore_target_callbacks(qapp, tmp_path, monkeypatch):
    monkeypatch.setenv("APPDATA", str(tmp_path / "roaming"))
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    app, store, *_ = _controller(qapp, settings=AppSettings(active_instances=()),
                                 pet_registry=PublishedRegistry(PetRegistrySnapshot((), ())))
    try:
        assert not app.instances
        hub = app.ui.open_hub("full_settings")
        page = hub.page
        _assert_empty(page)

        writes = len(store.saved)
        page._update_filters()
        for kind in page.batch_buttons:
            page._batch(kind)
        page._reset_pet()
        assert len(store.saved) == writes

        button(page, "tuningOpenGallery").click()
        assert hub.page_key == "gallery"
    finally:
        app.shutdown()
        collect_qt(qapp)


def test_ui_r02_r27_lost_target_discards_rows_and_recovers_filtered_batch_scope(make_app, monkeypatch):
    app = make_app("ziling")
    hub = app.ui.open_hub("full_settings")
    page = hub.page
    snapshot = app._pet_snapshot
    old_form = page.form_rows["default"]
    old_row = page.action_rows[0]
    page.search.setText("whiteBurstRight")
    mute_btn = button(page, "tuningBatch_mute")
    mute_btn.click()
    assert mute_btn.property("armed") is True
    assert not page.tuning.overrides("ziling").muted_actions
    mute_btn.click()
    before = page.tuning.overrides("ziling")
    assert before.muted_actions == {"whiteBurstLeft", "whiteBurstRight"}

    monkeypatch.setattr(app, "_pet_snapshot", PetRegistrySnapshot((), ()))
    writes = len(app.settings_store.saved)
    page._batch("unmute")
    page._reset_pet()
    page._update_filters()
    assert len(app.settings_store.saved) == writes
    assert page.tuning.overrides("ziling") == before
    hub.refresh()
    assert hub.page is page
    _assert_empty(page)
    assert old_form.parentWidget().parentWidget() is None
    assert old_row.parentWidget() is None

    monkeypatch.setattr(app, "_pet_snapshot", snapshot)
    hub.refresh()
    assert page.target_id == "ziling" and page.empty_target.isHidden()
    assert page.form_rows["default"] is not old_form
    assert old_row not in page.action_rows
    total = len(page.action_rows)
    assert len(page._visible_rows) == total > 1
    assert page.filter_scope.text() == f"当前显示 {total} / {total} 项，批量操作仅影响当前显示项"

    page.search.setText("pipaCast")
    assert len(page._visible_rows) == 1
    assert page.filter_scope.text() == f"当前显示 1 / {total} 项，批量操作仅影响当前显示项"
    button(page, "tuningBatch_mute").click()
    button(page, "tuningBatch_mute").click()
    assert page.tuning.overrides("ziling").muted_actions == before.muted_actions | {"pipaCast"}

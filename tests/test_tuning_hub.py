"""Exercise per-pet tuning from the real control room and quick popover."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractButton, QLabel, QStyle, QStyleOptionSpinBox

from test_ui_surfaces import button, click, library, make_app, quick
from shiyi_desktop_pet.ui.full_settings_page import FullSettingsPage, _percentages


def _open(app, qtbot):
    hub = app.ui.open_hub()
    click(hub, "nav_full_settings", qtbot)
    assert isinstance(hub.page, FullSettingsPage)
    return hub, hub.page


def _action(page, action_id, form=None):
    return next(item for item in page.action_rows
                if action_id in item.entry.ids and (form is None or item.entry.form == form))


def _scope(page, key):
    index = page.form_filter.findData(key)
    assert index >= 0
    page.form_filter.setCurrentIndex(index)


def _shown(page):
    return [item for item in page.action_rows if not item.isHidden()]


@pytest.mark.parametrize("kind", ["action", "form"])
def test_ui_fix_switch_discards_uncommitted_weight_and_rejects_retired_rows(make_app, qtbot, monkeypatch, kind):
    app = make_app("ziling")
    first = app.primary_instance
    second = app.spawn_pet("songyu", focus=False)
    hub = app.ui.open_hub("full_settings", instance_id=first.instance_id)
    page = hub.page
    action = _action(page, "moveLeft")
    audio = _action(page, "pipaCast").audio
    form = page.form_rows["default"]
    spin = (action if kind == "action" else form).weight.spin
    hub.scroll.ensureWidgetVisible(spin)
    spin.setFocus()
    qtbot.waitUntil(spin.hasFocus)
    spin.selectAll()
    qtbot.keyClicks(spin, "37")
    assert spin.lineEdit().text() == "37" and spin.value() != 37
    before = {key: page.tuning.overrides(key) for key in ("ziling", "songyu")}
    app.ui.open_hub("full_settings", instance_id=second.instance_id)
    assert page is hub.page and page.target_id == "songyu"
    assert all(page.tuning.overrides(key) == value for key, value in before.items())

    # Simulate callbacks already queued before retirement. Even replacing the
    # page's target by the original catalog cannot revive the old controls.
    controls = (action.weight.spin, form.weight.spin, audio, action.preview, action.reset, form.reset)
    assert all(widget.signalsBlocked() for widget in controls)
    for widget in controls:
        widget.blockSignals(False)
    commands = []
    monkeypatch.setattr(hub, "run", commands.append)
    for instance in (second, first):
        app.ui.open_hub("full_settings", instance_id=instance.instance_id)
        assert page.target_id == instance.pet_id
        action.weight.spin.valueChanged.emit(41)
        form.weight.spin.valueChanged.emit(43)
        audio.clicked.emit()
        action.preview.clicked.emit()
        assert all(page.tuning.overrides(key) == value for key, value in before.items())
        assert not commands
    current = _action(page, "moveLeft")
    current.weight.spin.setValue(39)
    page.form_rows["default"].weight.spin.setValue(36)
    action.reset.clicked.emit()
    form.reset.clicked.emit()
    assert page.tuning.overrides("ziling").action_weights["moveLeft"] == 39
    assert page.tuning.overrides("ziling").form_weights["default"] == 36
    assert page.tuning.overrides("songyu") == before["songyu"]


def test_probability_rounding_accounts_for_every_row():
    assert _percentages({"a": 2, "b": 2, "c": 2, "d": 0}) == {"a": 34, "b": 33, "c": 33, "d": 0}
    assert _percentages({"a": 0, "b": 0}) == {"a": 0, "b": 0}


@pytest.mark.parametrize(("pet_id", "pairs"), [
    ("ziling", (
        ("moveLeft", "moveRight"), ("burstLeft", "burstRight"),
        ("whiteMoveLeft", "whiteMoveRight"), ("whiteBurstLeft", "whiteBurstRight"),
        ("farewellMoveLeft", "farewellMoveRight"), ("farewellBurstLeft", "farewellBurstRight"),
        ("tiannanMoveLeft", "tiannanMoveRight"), ("tiannanBurstLeft", "tiannanBurstRight"),
        ("glamourMoveLeft", "glamourMoveRight"), ("glamourBurstLeft", "glamourBurstRight"),
        ("takeoffLeft", "takeoffRight"), ("landLeft", "landRight"),
    )),
    ("songyu", (("bellMoveLeft", "bellMoveRight"), ("guzhengMoveLeft", "guzhengMoveRight"))),
    ("shiyi", (("running-left", "running-right"),)),
])
def test_direction_pairs_render_once_and_edit_in_lockstep(make_app, qtbot, pet_id, pairs):
    app = make_app(pet_id, ui_theme="dark")
    hub, page = _open(app, qtbot)
    for left, right in pairs:
        item = _action(page, left)
        assert right in item.entry.ids and "左/右" in item.entry.label
        assert _action(page, right) is item
        assert sum(left in row.entry.ids or right in row.entry.ids for row in page.action_rows) == 1
        if item.weight:
            default = item.weight.spin.value()
            weight = (default + 17) % 100
            item.weight.spin.setValue(weight)
            assert page.tuning.overrides(pet_id).action_weights[left] == weight
            assert page.tuning.overrides(pet_id).action_weights[right] == weight
        if item.audio:
            item.audio.click()
            assert {left, right} <= page.tuning.overrides(pet_id).muted_actions
            item.audio.click()
            assert {left, right}.isdisjoint(page.tuning.overrides(pet_id).muted_actions)
    assert hub.page is page


def test_pair_probability_uses_both_ids_and_ignores_filters(make_app, qtbot):
    _hub, page = _open(make_app("ziling"), qtbot)
    move = _action(page, "moveLeft", "default")
    burst = _action(page, "burstLeft", "default")
    page.tuning.edit("ziling", action_weights={"moveLeft": 15, "moveRight": 25})
    burst.weight.spin.setValue(30)
    assert move.percent.text() == "40%" and burst.percent.text() == "60%"
    _scope(page, "default")
    page.search.setText("burstRight")
    assert _shown(page) == [burst]
    assert burst.percent.text() == "60%"
    page.search.clear()
    move.weight.spin.setValue(0)
    burst.weight.spin.setValue(0)
    assert move.percent.text() == burst.percent.text() == "仅手动"
    burst.preview.click()
    assert page.state.app.current_action == "burstLeft"


def test_multiform_matrix_fits_the_minimum_window(make_app, qtbot, qapp):
    hub, page = _open(make_app("ziling"), qtbot)
    hub.resize(700, 480)
    qapp.processEvents()
    assert page.width() == hub.scroll.viewport().width()
    assert page.form_rows["default"].reset.geometry().right() < page.form_rows["default"].width()
    for row in (page.matrix_header, *page.action_rows):
        assert row.columns[-1].geometry().right() < row.width()


def test_read_only_weight_badges_are_compact_and_centered(make_app, qtbot, qapp):
    _hub, page = _open(make_app("ziling"), qtbot)
    qapp.processEvents()
    for action_id, text in (("takeoffLeft", "起落衔接"), ("idle", "待机常驻"), ("enterWhite", "换形过渡")):
        weight_cell = _action(page, action_id).columns[3]
        badge = weight_cell.findChild(QLabel)
        assert badge.text() == text
        assert badge.height() == 22
        top = badge.y()
        bottom = weight_cell.height() - top - badge.height()
        assert abs(top - bottom) <= 1


def test_nangongwan_resident_pool_includes_fixed_weight(make_app, qtbot):
    _hub, page = _open(make_app("nangongwan"), qtbot)
    resident = _action(page, "rooftopIdle")
    assert resident.weight is None and resident.entry.fixed_label == "待机常驻"
    assert int(resident.percent.text().rstrip("%")) > 0
    assert len(set(page.form_colors.values())) == 2
    pool = [item for item in page.action_rows
            if (item.entry.form, item.entry.bucket) == (resident.entry.form, resident.entry.bucket)]
    assert sum(int(item.percent.text().rstrip("%")) for item in pool if item.percent.text().endswith("%")) == 100


@pytest.mark.parametrize(("pet_id", "action_id"), [("ziling", "enterWhite"), ("songyu", "summonBell")])
def test_fixed_transition_preview_plays_the_clip_in_instant_mode(make_app, qtbot, pet_id, action_id):
    app = make_app(pet_id, form_switch_mode="instant")
    _hub, page = _open(app, qtbot)
    previous_form = app.multiform.current_form
    transition = _action(page, action_id)
    assert transition.weight is None and transition.audio is not None
    transition.preview.click()
    assert app.current_action == action_id
    assert app.catalog.pet_id == pet_id and app.multiform.current_form == previous_form


def test_target_switch_keeps_active_pet_and_collapses_shiyi(make_app, qtbot, qapp):
    app = make_app("ziling", ui_theme="light")
    hub, page = _open(app, qtbot)
    assert set(page.target_buttons) == {"ziling", "songyu", "nangongwan", "shiyi"}
    assert hub.tuning_badge.isHidden()
    click(page, "tuningTarget_shiyi", qtbot)
    assert page.target_id == "shiyi" and app.catalog.pet_id == "ziling"
    assert page.single_form.isVisible() and "十一为单形态" in page.single_form.text()
    assert page.forms_frame.isHidden() and page.form_filter.isHidden()
    runner = _action(page, "running-left")
    assert runner.columns[1].isHidden() and page.matrix_header.columns[1].isHidden()
    assert not runner.preview.isEnabled() and "使用此灵伴" in runner.preview.toolTip()
    runner.weight.spin.setValue((runner.weight.spin.value() + 11) % 100)
    assert hub.tuning_badge.text() == "2" and hub.tuning_badge.isVisible()
    assert "2 项自定义" in page.stats.text()
    assert not page.tuning.overrides("ziling").count
    hub.resize(700, 480)
    qapp.processEvents()
    assert page.width() <= hub.scroll.viewport().width()
    assert runner.columns[-1].geometry().right() < runner.width()
    page.reset_pet_button.click()
    assert page.reset_pet_button.property("armed") is True
    assert page.tuning.overrides("shiyi").count == 2
    page.reset_pet_button.click()
    assert not page.tuning.overrides("shiyi").count
    assert hub.tuning_badge.isHidden() and app.catalog.pet_id == "ziling"


def test_form_editor_clamps_last_positive_weight_and_switches_modes(make_app, qtbot):
    app = make_app("ziling", auto_form_switch_enabled=True, form_switch_mode="instant")
    hub, page = _open(app, qtbot)
    defaults = dict(page.catalog.form_defaults)
    assert page.distribution.height() == 10 and len(page.form_rows) == 5
    click(page, "tuningRotation_locked", qtbot)
    assert page.locked_notice.isVisible() and not app.settings.auto_form_switch_enabled
    click(page, "tuningTransition_transition", qtbot)
    assert app.settings.form_switch_mode == "transition"
    assert hub.page is page
    for form, item in page.form_rows.items():
        if form != "default":
            item.weight.spin.setValue(0)
            assert item.percent.text() == "0% 仅手动"
    last = page.form_rows["default"]
    last.weight.spin.setValue(0)
    assert last.weight.spin.value() == 1 and last.percent.text() == "100%"
    assert page.form_guard.isVisible() and page.distribution.accessibleName().count("100%") == 1
    assert page.form_rows["whiteForm"].weight.spin.isEnabled()
    page.form_rows["whiteForm"].reset.click()
    assert page.form_rows["whiteForm"].weight.spin.value() == defaults["whiteForm"]
    assert not page.form_guard.isVisible()
    click(page, "tuningEqualizeForms", qtbot)
    assert len({item.weight.spin.value() for item in page.form_rows.values()}) == 1
    assert all(item.percent.text() == "20%" for item in page.form_rows.values())
    click(page, "tuningRotation_auto", qtbot)
    assert app.settings.auto_form_switch_enabled and page.locked_notice.isHidden()
    click(page, "tuningTarget_songyu", qtbot)
    assert not button(page, "tuningRotation_locked").isEnabled()
    assert not button(page, "tuningTransition_instant").isEnabled()
    page.form_rows["default"].weight.spin.setValue(17)
    click(page, "tuningEqualizeForms", qtbot)
    assert not page.tuning.overrides("songyu").form_weights
    assert app.catalog.pet_id == "ziling"


def test_filters_batch_and_readonly_transition_audio(make_app, qtbot):
    app = make_app("ziling", sound_enabled=False)
    _hub, page = _open(app, qtbot)
    assert page.global_mute.isVisible()
    click(page, "tuningEnableSound", qtbot)
    assert app.settings.sound_enabled and page.global_mute.isHidden()
    _scope(page, "whiteForm")
    click(page, "tuningFilter_audio", qtbot)
    assert _shown(page) and all(row.entry.audio_ids and row.entry.form == "whiteForm" for row in _shown(page))
    expected = {key for row in _shown(page) for key in row.entry.ids}
    click(page, "tuningBatch_mute", qtbot)
    assert button(page, "tuningBatch_mute").property("armed") is True
    click(page, "tuningBatch_mute", qtbot)
    assert page.tuning.overrides("ziling").muted_actions == expected
    click(page, "tuningBatch_unmute", qtbot)
    assert not page.tuning.overrides("ziling").muted_actions
    _scope(page, "")
    page.search.setText("enterWhite")
    transition = _action(page, "enterWhite")
    assert transition in _shown(page) and transition.weight is None and transition.audio is not None
    transition.audio.click()
    assert "enterWhite" in page.tuning.overrides("ziling").muted_actions
    transition.reset.click()
    assert "enterWhite" not in page.tuning.overrides("ziling").muted_actions

    page.search.setText("whiteBurstRight")
    burst = _action(page, "whiteBurstRight")
    burst.weight.spin.setValue((burst.weight.spin.value() + 7) % 100)
    burst.audio.click()
    click(page, "tuningFilter_custom", qtbot)
    assert _shown(page) == [burst]
    click(page, "tuningBatch_weights", qtbot)
    click(page, "tuningBatch_weights", qtbot)
    assert not page.tuning.overrides("ziling").action_weights and _shown(page) == [burst]
    click(page, "tuningBatch_defaults", qtbot)
    click(page, "tuningBatch_defaults", qtbot)
    assert not _shown(page) and page.empty.isVisible()
    assert not page.tuning.overrides("ziling").count

    page.search.clear()
    _scope(page, "*")
    click(page, "tuningFilter_movement", qtbot)
    assert all(item.entry.role in {"move", "burst", "flight"} and item.entry.form == "default"
               for item in _shown(page))
    click(page, "tuningFilter_interaction", qtbot)
    assert _shown(page) and all(item.entry.role == "interaction" for item in _shown(page))
    page.search.setText(_shown(page)[0].entry.label)
    assert len(_shown(page)) >= 1


def test_editing_an_all_zero_ini_uses_the_displayed_form_defaults(make_app, qtbot):
    _hub, page = _open(make_app("ziling"), qtbot)
    defaults = page.catalog.form_defaults
    page.tuning.edit("ziling", form_weights=dict.fromkeys(defaults, 0))
    assert {key: row.weight.spin.value() for key, row in page.form_rows.items()} == defaults
    page.form_rows["default"].weight.spin.setValue(0)
    assert page.tuning.overrides("ziling").form_weights == {"default": 0}
    assert page.form_guard.isHidden()
    assert page.form_rows["whiteForm"].weight.spin.value() == defaults["whiteForm"]


def test_live_slider_debounces_and_release_and_close_flush(make_app, qtbot):
    app = make_app("ziling")
    hub, page = _open(app, qtbot)
    store = app.settings_store
    weight = page.form_rows["default"].weight
    original = weight.slider.value()
    writes = len(store.saved)
    weight.slider.setSliderDown(True)
    weight.slider.setValue((original + 27) % 100)
    assert weight.spin.value() == weight.slider.value()
    assert page.form_rows["default"].percent.text() != "20%"
    assert len(store.saved) == writes
    weight.slider.setSliderDown(False)
    assert len(store.saved) == writes + 1
    weight.slider.setSliderDown(True)
    weight.slider.setValue((original + 32) % 100)
    qtbot.waitUntil(lambda: len(store.saved) == writes + 2, timeout=1000)
    weight.slider.setValue((original + 34) % 100)
    assert len(store.saved) == writes + 2
    hub.close()
    assert len(store.saved) == writes + 3
    assert app.ui.hub is None


@pytest.mark.parametrize("theme", ["dark", "light"])
def test_weight_spinbox_step_buttons_and_keyboard_keep_the_qt_range(make_app, qtbot, theme):
    _hub, page = _open(make_app("ziling", ui_theme=theme), qtbot)
    controls = page.form_rows["default"].weight
    spin = controls.spin

    def step_button(subcontrol):
        option = QStyleOptionSpinBox()
        spin.initStyleOption(option)
        area = spin.style().subControlRect(QStyle.ComplexControl.CC_SpinBox, option, subcontrol, spin)
        assert area.isValid()
        qtbot.mouseClick(spin, Qt.MouseButton.LeftButton, pos=area.center())

    spin.setValue(0)
    step_button(QStyle.SubControl.SC_SpinBoxDown)
    assert spin.value() == 0
    step_button(QStyle.SubControl.SC_SpinBoxUp)
    assert spin.value() == controls.slider.value() == 1
    spin.lineEdit().selectAll()
    qtbot.keyClicks(spin.lineEdit(), "100")
    qtbot.keyClick(spin, Qt.Key.Key_Return)
    assert spin.value() == controls.slider.value() == 100
    step_button(QStyle.SubControl.SC_SpinBoxUp)
    assert spin.value() == 100
    qtbot.keyClick(spin, Qt.Key.Key_Down)
    assert spin.value() == controls.slider.value() == 99


def test_popover_audio_and_hub_sync_without_recreating_controls(make_app, qtbot, qapp):
    app = make_app("ziling")
    hub, page = _open(app, qtbot)
    click(page, "tuningFilter_audio", qtbot)
    note = _action(page, "pipaCast").audio
    scroll = hub.scroll.verticalScrollBar()
    scroll.setValue(min(140, scroll.maximum()))
    previous = scroll.value()
    panel = quick(app)
    qapp.processEvents()
    pill = panel.findChild(QAbstractButton, "act_pipaCast")
    assert pill is not None and not note.isChecked()
    qtbot.mouseClick(pill, Qt.MouseButton.LeftButton, pos=pill._audio_hit_rect().center())
    assert note.isChecked() and pill._audio_muted and panel.isVisible()
    assert scroll.value() == previous and hub.page is page
    assert button(page, "tuningFilter_audio").isChecked()
    assert hub.findChild(QLabel, "tuningOverrideBadge").text() == "1"
    note.click()
    assert not note.isChecked() and not page.tuning.overrides("ziling").muted_actions
    pill = panel.findChild(QAbstractButton, "act_pipaCast")
    assert not pill._audio_muted
    qtbot.mouseClick(pill, Qt.MouseButton.LeftButton, pos=pill._audio_hit_rect().center())
    assert note.isChecked() and not hub.tuning_badge.isHidden()

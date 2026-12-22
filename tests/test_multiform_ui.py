from dataclasses import replace

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QAbstractButton, QLabel, QWidget

from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.ui.state import capabilities
from test_ui_surfaces import button, click, library, make_app, quick


def _verify_form_section(root, controller):
    form_section = root.findChild(QWidget, "formsSection")
    assert [item.text() for item in form_section.findChildren(QLabel)] == ["形态"]
    forms = [item for item in form_section.findChildren(QAbstractButton)
             if item.objectName() not in ("form_lock", "form_switch_mode")]
    assert [item.text() for item in forms] == [form.label for form in controller.catalog.forms]
    assert [item.text() for item in forms if item.isChecked()] == [controller.ui.state.form_label]
    assert all(item.isCheckable() for item in forms)
    assert not root.findChild(QWidget, "sequencesSection")
    all_buttons = root.findChildren(QAbstractButton)
    assert all(not item.objectName().startswith("sequence_") for item in all_buttons)
    assert all(item.text() not in {"恢复常态", "结束演出"} for item in all_buttons)
    tooltip = button(root, "showcase").toolTip()
    assert all(term in tooltip for term in ("各形态", "互动", "支持时", "短程御风", "较长的遁光"))


def test_popover_form_badge_and_single_action_fit(monkeypatch, make_app, qtbot, qapp):
    c = make_app("songyu", auto_form_switch_enabled=False, form_switch_mode="instant")
    popover = quick(c)
    commands = []
    dispatch = c.dispatch_menu

    def record(command):
        commands.append(command)
        dispatch(command)

    monkeypatch.setattr(c, "dispatch_menu", record)
    click(popover, "transformation_enterGuzheng", qtbot)
    assert commands[-1] == MenuCommand("form", "guzheng")
    assert c.multiform.current_form == "guzheng"
    qapp.processEvents()
    content = popover.scroll.widget()
    _verify_form_section(content, c)
    badge = content.findChild(QLabel, "formBadge")
    assert badge.text() == "大殿抚古筝态" and not badge.wordWrap()
    assert badge.contentsRect().width() >= badge.fontMetrics().horizontalAdvance(badge.text())
    assert badge.height() < 2 * badge.fontMetrics().lineSpacing()
    interaction = button(content, "act_guzhengPlay")
    idle = button(content, "move_guzhengIdle")
    assert interaction.text() == "瑶琴清韵"
    assert interaction.width() >= content.width() - 4
    assert idle.width() < interaction.width() / 2
    from shiyi_desktop_pet.ui.widgets import ScaleControl

    scale = content.findChild(ScaleControl)
    assert scale is not None and scale.presets is None
    assert scale.spinbox.height() <= scale.spinbox.sizeHint().height() + 4

    click(content, "restore", qtbot)
    assert commands[-1] == MenuCommand("form", c.catalog.default_form)
    assert c.multiform.current_form == c.catalog.default_form
    active = c.current_action
    click(popover.scroll.widget(), "restore", qtbot)
    assert c.current_action == active


def test_popover_all_forms_reveals_grouped_cross_form_actions(make_app, qtbot):
    c = make_app("songyu", auto_form_switch_enabled=False, form_switch_mode="instant")
    c.dispatch_menu(MenuCommand("form", "guzheng"))
    popover = quick(c)
    content = popover.scroll.widget()
    assert not button(content, "all_forms").isChecked()
    assert not content.findChild(QWidget, "interactions_bell")

    click(content, "all_forms", qtbot)
    content = popover.scroll.widget()
    assert button(content, "all_forms").isChecked()
    for form in c.catalog.forms:
        group = content.findChild(QWidget, f"interactions_{form.key}")
        labels = [item.text() for item in group.findChildren(QLabel)]
        assert labels[0] == form.label
        assert ("当前" in labels) == (form.key == c.multiform.current_form)
    for helper in ("takeoffRight", "landRight", "bellTakeoffRight", "bellLandRight"):
        assert not content.findChild(QAbstractButton, f"act_default_{helper}")
        assert not content.findChild(QAbstractButton, f"act_bell_{helper}")

    act = button(content, "act_bell_bellWave")
    popover.scroll.ensureWidgetVisible(act)
    qtbot.mouseClick(act, Qt.MouseButton.LeftButton)
    assert (c.multiform.current_form, c.current_action) == ("bell", "bellWave")
    assert button(popover.scroll.widget(), "all_forms").isChecked()
    click(popover.scroll.widget(), "all_forms", qtbot)
    assert button(popover.scroll.widget(), "act_bellWave").isVisible()


def test_popover_playing_shared_action_uses_its_selected_group(make_app, qtbot, library, monkeypatch):
    pet = library.by_id("songyu")
    action = "blowTea"
    bell = "bell"
    forms = tuple(
        replace(form, interaction_actions=(*form.interaction_actions, action)) if form.key == bell else form
        for form in pet.forms
    )
    snapshot = replace(library, pets=tuple(
        replace(pet, forms=forms) if definition.pet_id == pet.pet_id else definition
        for definition in library.pets
    ))
    c = make_app(pet.pet_id, snapshot=snapshot, auto_form_switch_enabled=False, form_switch_mode="instant")
    assert c.catalog.form_for_action(action, c.multiform.current_form) == c.catalog.default_form
    popover = quick(c)
    click(popover.scroll.widget(), "all_forms", qtbot)
    default_copy = button(popover.scroll.widget(), f"act_{c.catalog.default_form}_{action}")
    bell_copy = button(popover.scroll.widget(), f"act_{bell}_{action}")
    assert bell_copy.text() == default_copy.text()
    commands = []
    dispatch = c.dispatch_menu

    def record(command):
        commands.append(command)
        dispatch(command)

    monkeypatch.setattr(c, "dispatch_menu", record)
    popover.scroll.ensureWidgetVisible(bell_copy)
    qtbot.mouseClick(bell_copy, Qt.MouseButton.LeftButton)
    assert commands == [MenuCommand("action", action, bell)]
    assert (c.multiform.current_form, c.current_action) == (bell, action)


def test_hub_browses_all_forms_and_plays_actions_in_their_form(make_app, qtbot):
    c = make_app("songyu", auto_form_switch_enabled=False, form_switch_mode="instant")
    c.dispatch_menu(MenuCommand("form", "guzheng"))
    hub = c.ui.open_hub("actions")
    _verify_form_section(hub.page, c)
    assert button(hub.page, "action_scope_current").isChecked()
    assert hub.page.action_list.count() == 1
    click(hub.page, "action_scope_all", qtbot)
    assert button(hub.page, "action_scope_all").isChecked()
    items = [hub.page.action_list.item(i) for i in range(hub.page.action_list.count())]
    for action, form in (("blowTea", "default"), ("bellWave", "bell"), ("guzhengPlay", "guzheng")):
        item = next(i for i in items if i.data(Qt.ItemDataRole.UserRole) == action)
        assert item.data(hub.page._FORM_LABEL_ROLE) == c.ui.state.label_for_form(form)

    item = next(i for i in items if i.data(Qt.ItemDataRole.UserRole) == "blowTea")
    hub.page.action_list.setCurrentItem(item)
    assert "帧" not in hub.page.detail.text() and "播放" in hub.page.detail.text()
    click(hub.page, "actionDetails", qtbot)
    assert "帧" in hub.page.detail.text()
    click(hub.page, "actionDetails", qtbot)
    click(hub.page, "playAction", qtbot)
    assert (c.multiform.current_form, c.current_action) == ("default", "blowTea")
    assert button(hub.page, "action_scope_all").isChecked()
    assert hub.page.action_list.currentItem().data(Qt.ItemDataRole.UserRole) == "blowTea"


def test_ziling_shows_five_groups_and_audio_controls_without_sequence_controls(make_app, qtbot):
    c = make_app("ziling", auto_form_switch_enabled=False, form_switch_mode="instant")
    groups = {
        "default": ("salute", "veilTouch", "pipaCast", "bellAndOrbs", "dualOrbs"),
        "whiteForm": ("whiteWatch", "pendantGlow"),
        "lanternFarewell": ("farewellLook", "zhengPhrase", "passVial"),
        "tiannan": ("serveTea", "tiannanSmile"),
        "amethystDance": ("silkRibbonDance", "ankletStep", "waistSway", "charmWink", "lotusTiptoe"),
    }
    sequences = tuple(seq for seq in c.catalog.sequences if seq.show_in_menu)
    assert tuple(seq.key for seq in sequences) == (
        "flightSortie", "dunguangDash", "lanternReveal", "pavilionTea",
        "amethystDanceShow", "lotusCharmShow",
    )
    popover = quick(c)
    click(popover.scroll.widget(), "all_forms", qtbot)
    content = popover.scroll.widget()
    _verify_form_section(content, c)
    for form, actions in groups.items():
        group = content.findChild(QWidget, f"interactions_{form}")
        assert group is not None
        assert [item.objectName() for item in group.findChildren(QAbstractButton)] == [
            f"act_{form}_{action}" for action in actions
        ]
    labels = {seq.label for seq in sequences}
    assert not labels.intersection(c.menu_controller.flattened_labels())
    assert all("巡游" not in badge for badge in capabilities(c._pet_snapshot.by_id("ziling")))
    assert button(content, "sound").isEnabled()
    assert not content.findChild(QAbstractButton, "gaze")

    hub = c.ui.open_hub("actions")
    click(hub.page, "action_scope_all", qtbot)
    _verify_form_section(hub.page, c)
    directory = hub.page.action_list
    items = {directory.item(i).data(Qt.ItemDataRole.UserRole): directory.item(i)
             for i in range(directory.count())}
    assert set(items) == {action for actions in groups.values() for action in actions}
    for form, actions in groups.items():
        for action in actions:
            assert items[action].data(hub.page._FORM_LABEL_ROLE) == c.ui.state.label_for_form(form)
    assert not items["serveTea"].icon().isNull()
    assert items["tiannanSmile"].icon().isNull()
    assert hub.page.compass is None

    directory.setCurrentItem(items["serveTea"])
    click(hub.page, "playAction", qtbot)
    assert (c.multiform.current_form, c.current_action) == ("tiannan", "serveTea")
    assert hub.page.theme.raw_accent == "#72B9A6"


def test_all_forms_lists_declared_interactions_hidden_from_legacy_menu(make_app, qtbot):
    c = make_app("nangongwan", auto_form_switch_enabled=False, form_switch_mode="instant")
    rooftop = "moonlitRooftop"
    action = "rooftopMoonGaze"
    assert not c.catalog.definition(action).show_in_menu
    popover = quick(c)
    click(popover.scroll.widget(), "all_forms", qtbot)
    assert not popover.scroll.widget().findChild(QAbstractButton, f"act_{rooftop}_rooftopIdle")
    item = button(popover.scroll.widget(), f"act_{rooftop}_{action}")
    popover.scroll.ensureWidgetVisible(item)
    qtbot.mouseClick(item, Qt.MouseButton.LeftButton)
    assert (c.multiform.current_form, c.current_action) == (rooftop, action)
    click(popover.scroll.widget(), "all_forms", qtbot)
    assert button(popover.scroll.widget(), f"act_{action}").isVisible()

    c.dispatch_menu(MenuCommand("form", c.catalog.default_form))
    hub = c.ui.open_hub("actions")
    click(hub.page, "action_scope_all", qtbot)
    directory = hub.page.action_list
    item = next(directory.item(i) for i in range(directory.count())
                if directory.item(i).data(Qt.ItemDataRole.UserRole) == action)
    assert item.data(hub.page._FORM_LABEL_ROLE) == "月下屋檐"
    directory.setCurrentItem(item)
    click(hub.page, "playAction", qtbot)
    assert (c.multiform.current_form, c.current_action) == (rooftop, action)


@pytest.mark.parametrize("pet", ("songyu", "nangongwan", "ziling"))
def test_behavior_form_switch_mode_is_exposed_and_saved(make_app, qtbot, pet):
    c = make_app(pet)
    hub = c.ui.open_hub("behavior")
    page = hub.page
    caption = next(item for item in page.findChildren(QLabel) if item.text() == "切换形态方式")
    auto = button(page, "auto_form_switch_enabled")
    direct = button(page, "form_switch_mode_instant")
    transition = button(page, "form_switch_mode_transition")
    assert (direct.text(), transition.text()) == ("直接切换", "完整过渡")
    assert auto.mapTo(page, auto.rect().center()).y() < caption.mapTo(page, caption.rect().center()).y()
    assert transition.isChecked() and not direct.isChecked()
    click(page, "form_switch_mode_instant", qtbot)
    assert c.settings_store.saved[-1].form_switch_mode == "instant"
    assert button(hub.page, "form_switch_mode_instant").isChecked()


@pytest.mark.parametrize("theme", ("dark", "light"))
def test_form_header_mode_fits_and_syncs_both_surfaces(make_app, qtbot, qapp, theme):
    c = make_app("ziling", ui_theme=theme)
    qapp.setStyle("Fusion")
    popover = quick(c)
    section = popover.scroll.widget().findChild(QWidget, "formsSection")
    lock = button(section, "form_lock")
    mode = button(section, "form_switch_mode")
    assert mode.isChecked() and mode.text() == "完整过渡"
    assert mode.width() >= mode.sizeHint().width()
    assert lock.geometry().right() < mode.geometry().left() < mode.geometry().right() < section.width()
    click(section, "form_switch_mode", qtbot)
    assert c.settings_store.saved[-1].form_switch_mode == "instant"
    assert button(popover.scroll.widget(), "form_switch_mode").text() == "直接切换"
    hub = c.ui.open_hub("behavior")
    assert button(hub.page, "form_switch_mode_instant").isChecked()
    click(hub.page, "form_switch_mode_transition", qtbot)
    popover = quick(c)
    assert button(popover.scroll.widget(), "form_switch_mode").text() == "完整过渡"


def test_single_form_hides_form_browsing_and_switch_mode(make_app, qtbot):
    c = make_app("shiyi")
    popover = quick(c)
    assert not popover.findChild(QWidget, "formsSection")
    assert not popover.findChild(QWidget, "sequencesSection")
    assert not popover.findChild(QAbstractButton, "all_forms")
    hub = c.ui.open_hub("actions")
    assert not hub.page.findChild(QAbstractButton, "action_scope_all")
    click(hub, "nav_behavior", qtbot)
    assert not hub.page.findChild(QAbstractButton, "form_switch_mode_instant")
    assert "切换形态方式" not in [item.text() for item in hub.page.findChildren(QLabel)]


def test_long_form_labels_reflow_with_default_form_first(make_app, qapp, monkeypatch):
    c = make_app("songyu")
    forms = tuple(replace(form, label="长形态名称" * 16) for form in reversed(c.catalog.forms))
    monkeypatch.setattr(c.catalog, "forms", forms)
    popover = quick(c)
    qapp.processEvents()
    content = popover.scroll.widget()
    section = content.findChild(QWidget, "formsSection")
    pills = [item for item in section.findChildren(QAbstractButton) if item.objectName() not in ("form_lock", "form_switch_mode")]
    assert pills[0] is button(section, "restore")
    assert all(pill.geometry().right() < section.width() for pill in pills)
    assert content.width() <= popover.scroll.viewport().width()
    badge = content.findChild(QLabel, "formBadge")
    assert not badge.wordWrap() and badge.width() < badge.sizeHint().width()

    hub = c.ui.open_hub("actions")
    hub.resize(hub.minimumSize())
    qapp.processEvents()
    assert hub.page.width() <= hub.scroll.viewport().width()

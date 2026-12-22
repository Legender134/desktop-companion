import json

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QPushButton

from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.ui import theme, widgets
from shiyi_desktop_pet.ui.state import capabilities
from shiyi_desktop_pet.ui.widgets import SpiritPillButton
from test_burst_playback import burst_app, burst_pack
from test_ui_surfaces import button, library, make_app, quick


LEFT = Qt.MouseButton.LeftButton


def audio_pill(popover):
    action, pill = popover._audio_pills[0]
    assert pill.audio and not pill._audio_hit_rect().isEmpty()
    return action, pill


@pytest.mark.parametrize("global_sound", [True, False])
def test_audio_hit_zone_changes_only_mute_and_whisper(make_app, qtbot, qapp, global_sound):
    app = make_app("ziling", sound_enabled=global_sound)
    popover = quick(app)
    qapp.processEvents()
    action, pill = audio_pill(popover)
    audio_pos = pill._audio_hit_rect().center()
    action_pos = pill.rect().center()
    assert pill._audio_hit_rect().width() == 28 and pill.height() == 30
    assert not pill.findChildren(QPushButton)
    previous_action = app.current_action

    qtbot.mouseMove(pill, action_pos)
    assert pill.hint in popover.whisper.summary.text()
    qtbot.mouseMove(pill, audio_pos)
    expected = "专属音效已开启" if global_sound else "全局声音已关"
    assert expected in popover.whisper.summary.text()
    qtbot.mouseClick(pill, LEFT, pos=audio_pos)
    assert action in popover.tuning.overrides("ziling").muted_actions
    assert "已单独静音" in popover.whisper.summary.text()
    assert app.current_action == previous_action
    assert app.settings.sound_enabled == global_sound
    assert popover.isVisible() and popover is app.ui.popover
    assert popover.findChild(SpiritPillButton, pill.objectName()) is pill

    qtbot.mouseMove(pill, action_pos)
    assert pill.hint in popover.whisper.summary.text()
    qtbot.mouseClick(pill, LEFT, pos=action_pos)
    assert app.current_action == action
    assert popover.isVisible()
    qtbot.mouseClick(pill, LEFT, pos=audio_pos)
    assert action not in popover.tuning.overrides("ziling").muted_actions
    assert app.current_action == action


def test_no_audio_uses_whole_pill_and_cross_zone_release_does_not_play(make_app, qtbot, qapp):
    app = make_app("ziling")
    popover = quick(app)
    qapp.processEvents()
    action, pill = audio_pill(popover)
    idle = app.current_action
    split_pos, main_pos = pill._audio_hit_rect().center(), pill.rect().center()
    qtbot.mousePress(pill, LEFT, pos=split_pos)
    qtbot.mouseRelease(pill, LEFT, pos=main_pos)
    qtbot.mousePress(pill, LEFT, pos=main_pos)
    qtbot.mouseRelease(pill, LEFT, pos=split_pos)
    assert app.current_action == idle
    assert action not in popover.tuning.overrides("ziling").muted_actions

    popover.close()
    app = make_app("shiyi")
    popover = quick(app)
    pill = button(popover, "act_waving")
    assert not pill.audio and pill._audio_hit_rect().isEmpty()
    far_right = pill.rect().center()
    far_right.setX(pill.width() - 3)
    qtbot.mouseClick(pill, LEFT, pos=far_right)
    assert app.current_action == "waving"


def test_burst_audio_toggles_both_directions_in_current_form(make_app, qtbot):
    app = make_app("ziling", form_switch_mode="instant")
    popover = quick(app)
    burst = button(popover, "burst_audio")
    assert burst.width() >= 64 and burst.height() >= 22
    original = app.current_action
    qtbot.mouseClick(burst, LEFT)
    assert popover.tuning.overrides("ziling").muted_actions == {"burstLeft", "burstRight"}
    assert app.current_action == original and popover.isVisible()
    qtbot.mouseClick(burst, LEFT)
    assert not popover.tuning.overrides("ziling").muted_actions

    app.dispatch_menu(MenuCommand("form", "whiteForm"))
    qtbot.mouseClick(button(popover, "burst_audio"), LEFT)
    assert popover.tuning.overrides("ziling").muted_actions == {"whiteBurstLeft", "whiteBurstRight"}


def test_no_burst_audio_toggle_when_form_has_no_audio(make_app):
    for pet in ("shiyi", "nangongwan"):
        popover = quick(make_app(pet))
        assert popover.findChild(SpiritPillButton, "burst_audio") is None


@pytest.mark.parametrize("one_direction", (False, True))
def test_burst_audio_toggle_tracks_only_playable_directions(
    burst_pack, burst_app, qtbot, one_direction,
):
    path = burst_pack / "burstTest" / "pet.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    del manifest["actions"]["dashLeft"]["audio"]
    if one_direction:
        del manifest["actions"]["dashLeft"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    app, *_ = burst_app(location="center")
    pet = app.pet_registry.snapshot.by_id("burstTest")
    labels = capabilities(pet)
    assert ("疾行" if one_direction else "双向疾行") in labels

    popover = quick(app)
    audio_button = button(popover, "burst_audio")
    app.tuning.edit("burstTest", muted_actions={"dashRight": True})
    assert audio_button._audio_muted
    qtbot.mouseClick(audio_button, LEFT)
    assert not app.tuning.overrides("burstTest").muted_actions
    qtbot.mouseClick(audio_button, LEFT)
    assert app.tuning.overrides("burstTest").muted_actions == {"dashRight"}


def test_real_mouse_clicks_sync_audio_while_both_surfaces_stay_open(make_app, qtbot):
    app = make_app("ziling")
    hub = app.ui.open_hub("full_settings")
    note = button(hub.page, "tuningAction_pipaCast_audio")
    hub.scroll.ensureWidgetVisible(note)
    popover = quick(app)
    pill = button(popover, "act_pipaCast")
    quit_button = popover.whisper.quit_button
    qtbot.waitUntil(popover.isActiveWindow)
    qtbot.mouseClick(quit_button, LEFT)
    assert quit_button.armed and not note.isChecked()

    hub.activateWindow()
    qtbot.waitUntil(hub.isActiveWindow)
    qtbot.mouseClick(note, LEFT)
    assert app.ui.popover is popover and popover.isVisible() and hub.isVisible()
    assert not quit_button.armed
    assert note.isChecked() and pill._audio_muted
    assert "pipaCast" in app.tuning.overrides("ziling").muted_actions
    assert app.ui.focus_blocks_digits

    popover.activateWindow()
    qtbot.waitUntil(popover.isActiveWindow)
    previous_action = app.current_action
    qtbot.mouseClick(pill, LEFT, pos=pill._audio_hit_rect().center())
    assert app.ui.popover is popover and popover.isVisible() and hub.isVisible()
    assert not note.isChecked() and not pill._audio_muted
    assert "pipaCast" not in app.tuning.overrides("ziling").muted_actions
    assert app.current_action == previous_action
    assert app.ui.focus_blocks_digits

    assert app.ui.open_hub("full_settings") is hub
    assert app.ui.popover is None


def test_quit_uses_two_clicks_and_same_exit_command(make_app, qtbot, monkeypatch):
    monkeypatch.setattr(widgets, "reduced_motion", lambda: False)
    app = make_app("ziling")
    popover = quick(app)
    commands = []
    quit_requests = []
    dispatch = app.dispatch_menu

    def record(command):
        commands.append(command)
        dispatch(command)

    monkeypatch.setattr(app, "dispatch_menu", record)
    monkeypatch.setattr(app, "request_quit", lambda: quit_requests.append(True))
    quit_button = button(popover, "quit")
    assert quit_button is popover.whisper.quit_button
    assert (quit_button.width(), quit_button.height()) == (54, 24)
    geometry = popover.geometry()
    qtbot.mouseClick(quit_button, LEFT)
    assert quit_button.armed and quit_button.text() == "再点退出"
    assert (quit_button.width(), quit_button.height()) == (78, 24)
    assert quit_button._timer.interval() == 3000
    assert quit_button._countdown.state() == widgets.QVariantAnimation.State.Running
    assert popover.whisper.summary.text() == "再点一次暂别紫灵 · 3秒后自动取消"
    assert popover.geometry() == geometry
    assert commands == []
    qtbot.mouseClick(quit_button, LEFT)
    assert commands == [MenuCommand("quit")]
    assert quit_requests == [True]
    assert not quit_button.armed


def test_quit_timeout_and_reduced_motion(make_app, qtbot, monkeypatch):
    monkeypatch.setattr(widgets, "reduced_motion", lambda: True)
    popover = quick(make_app())
    quit_button = button(popover, "quit")
    qtbot.mouseClick(quit_button, LEFT)
    assert quit_button.armed and quit_button._timer.isActive()
    assert quit_button._countdown.state() == widgets.QVariantAnimation.State.Stopped
    qtbot.waitUntil(lambda: not quit_button.armed, timeout=3500)
    assert quit_button.text() == "退出"
    assert "再点一次" not in popover.whisper.summary.text()


@pytest.mark.parametrize("dismiss", ["other", "details", "escape", "close", "hide"])
def test_armed_quit_cancels_when_interrupted(make_app, qtbot, dismiss):
    app = make_app("ziling")
    popover = quick(app)
    quit_button = button(popover, "quit")
    qtbot.mouseClick(quit_button, LEFT)
    assert quit_button.armed
    if dismiss == "other":
        _, pill = audio_pill(popover)
        qtbot.mouseClick(pill, LEFT, pos=pill._audio_hit_rect().center())
    elif dismiss == "details":
        qtbot.mouseClick(button(popover, "details"), LEFT)
    elif dismiss == "escape":
        qtbot.keyClick(quit_button, Qt.Key.Key_Escape)
        assert app.ui.popover is None
    else:
        getattr(popover, dismiss)()
    assert not quit_button.armed and not quit_button._timer.isActive()


@pytest.mark.parametrize("mode", ["dark", "light", "high_contrast"])
def test_quit_and_warning_text_meet_aa(qapp, monkeypatch, mode):
    if mode == "high_contrast":
        class HighContrastHints:
            def accessibility(self):
                return self

            def contrastPreference(self):
                return Qt.ContrastPreference.HighContrast

        monkeypatch.setattr(theme, "platform_hints", HighContrastHints)
    t = theme.make_theme(mode, "ziling", "default")
    for ink, fill in ((t.danger_fg, t.danger_bg), (t.armed_fg, t.armed_bg), (t.warning, t.warning_bg)):
        assert theme.contrast(ink, fill) >= 4.5
    if mode != "high_contrast":
        assert t.armed_bg == {"dark": "#8c2d32", "light": "#b4232a"}[mode]

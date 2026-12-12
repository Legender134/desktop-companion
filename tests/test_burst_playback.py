"""Burst playback through the controller and real HD row strips."""

import json
import wave
from dataclasses import replace
from unittest.mock import Mock

import pytest
from PySide6.QtCore import QEvent, QObject, QPointF, Qt, Signal
from PySide6.QtGui import QColor, QImage
from PySide6.QtMultimedia import QSoundEffect

from app_support import _controller
from pack_support import dynamic_manifest
from shiyi_desktop_pet import audio_player
from shiyi_desktop_pet.behavior import BehaviorMode
from shiyi_desktop_pet.geometry import Point, Rect
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.playback_coordinator import PlaybackOwner
from shiyi_desktop_pet.settings import AppSettings
from test_sequence_motion import AnimationClock


AREA = Rect(-640, -80, 1920, 1000)


@pytest.fixture
def burst_pack(tmp_path):
    manifest = dynamic_manifest("burstTest")
    strips = [f"row{index}.webp" for index in range(5)]
    manifest["pixelRatio"] = 2.0
    manifest["atlases"]["character"] = {
        "path": strips[0], "cellWidth": 16, "cellHeight": 24, "rowStrips": strips,
    }
    actions = manifest["actions"]
    for action in actions.values():
        action["layers"] = [{**action["layers"][0], "anchorX": 8, "anchorY": 24}]
    actions["manualShowcase"]["layers"][0]["row"] = 0
    actions["gaze"] = {
        **actions["rest"], "role": "gaze", "frameCount": 16, "showInMenu": False,
    }
    manifest["forms"]["default"]["gazeAction"] = "gaze"
    for side, row in (("Right", 3), ("Left", 4)):
        action = actions["dash" + side]
        action.pop("mirrorOf", None)
        del action["frameMs"]
        action.update(
            audio=f"dash{side}.wav", holdMs=100,
            frameDurations=[35, 45, 55, 65, 75, 85, 95, 105],
        )
        action["layers"][0]["row"] = row

    def sequence(*action_ids):
        return {"label": "Dash", "showInMenu": True, "steps": [
            {"action": action, "repeatCount": 1, "holdMs": 0, "safeStopAfter": True}
            for action in action_ids
        ]}

    manifest["sequences"] = {
        "dunguangDash": sequence("dashRight"),
        "combo": sequence("manualShowcase", "dashRight"),
    }
    pack = tmp_path / manifest["id"]
    pack.mkdir()
    (pack / "pet.json").write_text(json.dumps(manifest), encoding="utf-8")
    for index, name in enumerate(strips):
        strip = QImage(8 * 16, 24, QImage.Format.Format_RGBA8888)
        strip.fill(QColor(40 + index * 40, 120, 200, 255))
        strip.setPixelColor(0, 0, QColor(0, 0, 0, 0))
        assert strip.save(str(pack / name), "WEBP", 100)
    for side in ("Right", "Left"):
        with wave.open(str(pack / f"dash{side}.wav"), "wb") as audio:
            audio.setparams((1, 2, 8000, 0, "NONE", "not compressed"))
            audio.writeframes(bytes(1600))
    return tmp_path


@pytest.fixture
def burst_app(qapp, burst_pack, monkeypatch):
    apps = []

    def create(*, location="right", wander=False):
        app, *_ = _controller(
            qapp, pet_registry=PetRegistry(burst_pack, None),
            settings=AppSettings(
                pet_id="burstTest", scale_percent=125, gaze_enabled=False,
                wander_enabled=wander, autonomous_actions_enabled=False,
                auto_form_switch_enabled=False, auto_update_check_enabled=False,
            ),
        )
        apps.append(app)
        clock = AnimationClock(app)
        app._current_screen_area = lambda: AREA
        app.start()
        x = {
            "left": AREA.x, "center": AREA.x + AREA.width // 2,
            "right": AREA.x + AREA.width - app._pet_size().width,
        }[location]
        app._move_window(Point(x, 200))
        audio = Mock()
        monkeypatch.setattr(app._audio_player, "play", audio)
        pending = []

        def defer(work, payload):
            generation = app._preloader.cancel()
            pending.append((generation, work, payload))
            return generation

        monkeypatch.setattr(app._preloader, "request", defer)
        return app, clock, audio, pending

    yield create
    for app in apps:
        app.shutdown()


def _complete(app, request, *, decode=True):
    generation, work, payload = request
    if decode:
        work()
    app._on_preload_finished(generation, payload, None)


@pytest.mark.parametrize(
    ("entry", "location", "performed"), (
        ("manual", "left", "dashRight"),
        ("manual", "center", "dashRight"),
        ("manual", "right", "dashLeft"),
        ("sequence", "right", "dashLeft"),
        ("wander", "right", "dashLeft"),
    ),
)
def test_cold_burst_starts_actual_hd_direction_when_its_row_is_ready(
    burst_app, monkeypatch, entry, location, performed,
):
    app, clock, audio, pending = burst_app(location=location, wander=entry == "wander")
    start = app._pet_position()
    events = []
    show = app._show_frame

    def show_frame(frame):
        if frame.identity[1] == performed:
            events.append(("frame", frame.identity[3]))
            if len(events) == 1:
                clock.now += 200
        show(frame)

    monkeypatch.setattr(app, "_show_frame", show_frame)
    audio.side_effect = lambda path, **kwargs: events.append(("audio", path.name))
    app.animation_timer.setInterval(50)
    assert app.catalog.needs_async_preload(performed)
    if entry == "manual":
        app.dispatch_menu(MenuCommand("action", "dashRight"))
    elif entry == "sequence":
        app.dispatch_menu(MenuCommand("sequence", "dunguangDash"))
    else:
        monkeypatch.setattr(app._rng, "randint", lambda lower, upper: upper)
        app.begin_wander()
    assert len(pending) == 1
    clock.tick(500)
    assert not events
    assert app._pet_position() == start
    assert performed not in app._last_action_played_ms

    _complete(app, pending[0])

    assert not app.catalog.needs_async_preload(performed)
    opposite = "dashRight" if performed == "dashLeft" else "dashLeft"
    assert app.catalog.needs_async_preload(opposite)
    assert events[:2] == [("frame", 0), ("audio", f"{performed}.wav")]
    assert app.timeline.started_ms == app._last_action_played_ms[performed] == 700
    assert app.window.current_frame.identity[1:4:2] == (performed, 0)
    assert app.animation_timer.interval() == app.catalog.spec(performed).frame_start_ms(1)
    assert app._pet_position() == start
    target = app.wander_target if entry == "wander" else app._manual_burst_target
    assert target is not None
    assert (target.x - start.x) * app.catalog.definition(performed).direction > 280


def test_warm_manual_burst_draws_first_frame_and_retimes_idle_timer(burst_app):
    app, clock, audio, pending = burst_app(location="left")
    app._startup_media(lambda: app.catalog.rendered_frame("dashRight", 0))
    app.animation_timer.setInterval(50)
    clock.now = 200
    app.trigger_action("dashRight")
    assert not pending
    assert app.window.current_frame.identity[1:4:2] == ("dashRight", 0)
    assert app.animation_timer.interval() == app.catalog.spec("dashRight").frame_start_ms(1)
    assert app.timeline.started_ms == 200
    audio.assert_called_once()


@pytest.mark.parametrize("replacement", ("warm_action", "drag"))
def test_warm_action_and_drag_invalidate_pending_burst(burst_app, replacement):
    app, clock, audio, pending = burst_app()
    app.trigger_action("dashRight")
    assert len(pending) == 1
    if replacement == "warm_action":
        app.trigger_action("manualShowcase")
        assert app.behavior.current_action == "manualShowcase"
    else:
        app._begin_drag()
        assert app.behavior.mode is BehaviorMode.DRAGGING
    state = app.behavior.mode, app.behavior.current_action, app.timeline.started_ms
    start = app._pet_position()
    clock.now = 150
    _complete(app, pending[0], decode=False)
    assert (app.behavior.mode, app.behavior.current_action, app.timeline.started_ms) == state
    assert app._pet_position() == start
    assert app._manual_burst_target is None
    audio.assert_not_called()


def test_finish_drag_restarts_animation_after_cancelling_preload(burst_app):
    app, clock, _, pending = burst_app(location="left")
    app.trigger_action("dashRight")
    assert len(pending) == 1
    assert app._pending_playback is PlaybackOwner.MANUAL

    # Qt deactivates a single-shot timer before calling its timeout slot.
    app.animation_timer.stop()
    clock.tick(500)
    assert not app.animation_timer.isActive()

    app._begin_drag()
    assert app.behavior.mode is BehaviorMode.DRAGGING
    assert app._pending_playback is None
    assert app._preloader.generation != pending[0][0]

    app._finish_drag(app.window.pet_position().toPoint())

    assert app.behavior.mode is BehaviorMode.IDLE
    assert app.animation_timer.isActive()


def test_finish_drag_restarts_animation_after_opening_request_is_rejected_during_drag(burst_app):
    app, clock, _, pending = burst_app(location="left")
    start = Mock()
    app._begin_drag()
    app._start_when_ready("dashRight", PlaybackOwner.MANUAL, start)
    assert not pending
    assert app._pending_playback is None

    app.animation_timer.stop()
    clock.now = 500
    assert app.behavior.mode is BehaviorMode.DRAGGING
    start.assert_not_called()

    app._finish_drag(app.window.pet_position().toPoint())

    assert app.behavior.mode is BehaviorMode.IDLE
    assert app.animation_timer.isActive()


def test_interrupt_wander_restarts_animation_after_cancelling_preload(burst_app, monkeypatch):
    app, clock, _, pending = burst_app(wander=True)
    monkeypatch.setattr(app._rng, "randint", lambda lower, upper: upper)
    app.begin_wander()
    assert len(pending) == 1
    assert app._pending_playback is PlaybackOwner.WANDER

    app.animation_timer.stop()
    clock.tick(500)
    assert not app.animation_timer.isActive()

    assert app._interrupt_wander(reschedule=False)

    assert app._pending_playback is None
    assert app.wander_target is None
    assert not app.wander_timer.isActive()
    assert app.animation_timer.isActive()


@pytest.mark.parametrize("cold", (False, True))
def test_fixed_look_interrupts_manual_burst_without_resuming_it(burst_app, monkeypatch, cold):
    app, clock, audio, pending = burst_app()
    if not cold:
        app._startup_media(lambda: app.catalog.rendered_frame("dashLeft", 0))
    app.trigger_action("dashRight")
    if not cold:
        clock.tick(250)
        assert app._manual_burst_target is not None
        assert app._pet_position().x > app._manual_burst_target.x
        audio.assert_called_once()

    position = app._pet_position()
    audio.reset_mock()
    stop = Mock(wraps=app._audio_player.stop)
    monkeypatch.setattr(app._audio_player, "stop", stop)
    app.dispatch_menu(MenuCommand("look", 0.0))
    assert app.behavior.mode is BehaviorMode.GAZE
    assert app.window.current_frame.identity[1] == "gaze"
    assert app._manual_burst_target is None
    if cold:
        _complete(app, pending[0], decode=False)
    else:
        stop.assert_called()

    app.dispatch_menu(MenuCommand("free_look"))
    clock.tick(1500)
    assert app.current_action == "rest"
    assert app._pet_position() == position
    audio.assert_not_called()


def test_fixed_look_interrupts_burst_in_a_form_without_gaze(burst_pack, burst_app):
    manifest_path = burst_pack / "burstTest" / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    alternate = dict(manifest["forms"]["default"], label="Alternate")
    del alternate["gazeAction"]
    manifest["forms"]["alternate"] = alternate
    manifest["formRotation"] = {"mode": "peerUniform"}
    manifest["formTransitionEffect"] = {"action": "manualShowcase", "swapFrame": 0}
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    app, clock, _, pending = burst_app(location="left")
    app.dispatch_menu(MenuCommand("form_switch_mode", "instant"))
    app.dispatch_menu(MenuCommand("form", "alternate"))
    assert app._current_form() == "alternate" and not app.catalog.supports_gaze_for("alternate")
    app.trigger_action("dashRight")
    _complete(app, pending.pop())
    clock.tick(200)
    position = app._pet_position()
    app.dispatch_menu(MenuCommand("look", 0.0))
    assert app.timeline.action == app.catalog.idle_action_for("alternate")
    assert app._manual_burst_target is None
    app.dispatch_menu(MenuCommand("free_look"))
    clock.tick(1200)
    assert app._pet_position() == position


def test_fixed_look_discards_pending_autonomous_burst(burst_app, monkeypatch):
    app, clock, audio, pending = burst_app(wander=True)
    monkeypatch.setattr(app._rng, "randint", lambda lower, upper: upper)
    app.begin_wander()
    assert len(pending) == 1
    assert app.wander_target is not None
    position = app._pet_position()

    app._playback.request_fixed_look(app, 0.0)
    _complete(app, pending[0], decode=False)
    clock.tick(1000)

    assert app.behavior.mode is BehaviorMode.GAZE
    assert app.window.current_frame.identity[1] == "gaze"
    assert app.wander_target is None
    assert app._pet_position() == position
    assert not {"dashRight", "dashLeft"}.intersection(app._last_action_played_ms)
    audio.assert_not_called()


def test_manual_fixed_distance_burst_reverses_at_edge(burst_pack, burst_app, qtbot):
    path = burst_pack / "burstTest" / "pet.json"
    manifest = json.loads(path.read_text(encoding="utf-8"))
    for action in ("dashRight", "dashLeft"):
        del manifest["actions"][action]["travelDistanceRatio"]
    path.write_text(json.dumps(manifest), encoding="utf-8")
    app, clock, audio, pending = burst_app()
    position = app._pet_position()
    app.trigger_action("dashRight")
    _complete(app, pending[0])
    assert app.behavior.current_action == "dashLeft"
    target = Point(position.x - 400, position.y)
    assert app._manual_burst_target == target
    assert audio.call_args.args[0].name == "dashLeft.wav"
    clock.finish_action()
    qtbot.waitUntil(lambda: app._pet_position() == target)


def test_pending_scripted_burst_is_not_advanced_by_completed_clip(burst_app, qtbot):
    app, clock, audio, pending = burst_app()
    app.trigger_sequence("combo")
    assert app.behavior.current_action == "manualShowcase"
    clock.finish_action()
    assert len(pending) == 1
    clock.tick(clock.now + 75)
    assert app.multiform.playing_sequence
    assert len(pending) == 1
    audio.assert_not_called()
    _complete(app, pending[0])
    assert app.behavior.current_action == "dashLeft"
    assert app.timeline.action == "dashRight"
    assert app.timeline.started_ms == clock.now
    audio.assert_called_once()
    clock.finish_action()
    qtbot.waitUntil(lambda: not app.multiform.playing_sequence)


def test_instant_sequence_replacement_keeps_new_sequence_after_old_preload_is_cancelled(burst_app, qtbot):
    app, clock, audio, pending = burst_app(location="left")
    assert app.trigger_sequence("dunguangDash")
    assert app._pending_playback is PlaybackOwner.SCRIPTED
    old = pending.pop()

    assert app.trigger_sequence("combo", switch_mode="instant")
    assert app.multiform.playing_sequence
    assert app.behavior.current_action == "manualShowcase"
    _complete(app, old, decode=False)
    audio.assert_not_called()

    clock.finish_action()
    assert app._pending_playback is PlaybackOwner.SCRIPTED
    _complete(app, pending.pop())
    assert app.multiform.playing_sequence
    assert app.behavior.current_action == "dashRight"
    audio.assert_called_once()

    clock.finish_action()
    qtbot.waitUntil(lambda: not app.multiform.playing_sequence)
    assert app.timeline.action == "rest"


def test_scripted_burst_cancels_without_snapping_on_drag(burst_app, qtbot):
    app, clock, _, pending = burst_app(location="left")
    app.trigger_sequence("dunguangDash")
    _complete(app, pending[0])
    start = app._pet_position()
    target = app._manual_burst_target
    clock.tick(240)
    qtbot.waitUntil(lambda: app._pet_position().x > start.x)
    midflight = app._pet_position()
    assert start.x < midflight.x < target.x

    app._begin_drag()

    assert app._pet_position() == midflight
    assert app._manual_burst_start is None and app._manual_burst_target is None
    assert app.behavior.current_action is None
    assert app.behavior.mode is BehaviorMode.DRAGGING


@pytest.mark.parametrize("owner", ("manual", "sequence", "wander"))
def test_burst_miss_holds_displacement_until_pose_is_available(burst_app, qtbot, monkeypatch, owner):
    app, clock, _, pending = burst_app(location="left", wander=owner == "wander")
    if owner == "wander":
        monkeypatch.setattr(app._rng, "randint", lambda lower, upper: upper)
        app.begin_wander()
    elif owner == "sequence":
        app.trigger_sequence("dunguangDash")
    else:
        app.trigger_action("dashRight")
    _complete(app, pending[0])
    action = app.timeline.action
    start = app._pet_position()
    miss = True
    show = app._show_action_frame

    def show_pose(visual, index, **kwargs):
        if miss and visual == action and index == 4:
            return False
        return show(visual, index, **kwargs)

    monkeypatch.setattr(app, "_show_action_frame", show_pose)
    now = app.timeline.started_ms + app.catalog.spec(action).frame_start_ms(4)
    clock.tick(now)
    assert app._pet_position() == start
    assert app.window.current_frame.identity[3] == 0

    miss = False
    clock.tick(now + 1)
    qtbot.waitUntil(lambda: app._pet_position().x > start.x)
    assert app.window.current_frame.identity[3] == 4


def test_fixed_look_releases_pending_non_burst_manual_action(burst_app):
    app, clock, _, pending = burst_app()
    app.trigger_action("hello")
    assert app.behavior.current_action == "hello"
    assert app._pending_playback is PlaybackOwner.MANUAL
    app.dispatch_menu(MenuCommand("look", 0.0))
    _complete(app, pending[0], decode=False)
    clock.tick(500)
    assert app.behavior.mode is BehaviorMode.GAZE
    assert app.behavior.current_action is None
    assert app.timeline.action == "rest"
    assert app.window.current_frame.identity[1] == "gaze"


def test_leaving_drag_after_action_request_cannot_strand_manual_mode(burst_app):
    app, _, _, pending = burst_app(location="left")
    app._begin_drag()
    app.trigger_action("dashRight")
    for request in pending:
        _complete(app, request)
    app._finish_drag(app.window.pet_position().toPoint())
    assert app._pending_playback is None
    assert app.behavior.current_action is None and app.behavior.mode is BehaviorMode.IDLE
    assert app.timeline.action == "rest"
    assert app._manual_burst_start is None and app._manual_burst_target is None


def test_settings_keep_wander_and_menu_hotkey_drag_and_wander_cancel_click(burst_app, monkeypatch):
    app, _, _, _ = burst_app(location="left", wander=True)
    monkeypatch.setattr(app._rng, "randint", lambda lower, upper: upper)
    click_timer = app.window._single_click_timer
    click_timer.start(1000)
    app.begin_wander()
    assert not click_timer.isActive()
    target = app.wander_target
    assert target is not None
    click_timer.start(1000)
    app.dispatch_menu(MenuCommand("toggle", False, "sound_enabled"))
    assert not click_timer.isActive()
    assert app.wander_target == target
    click_timer.start(1000)
    monkeypatch.setattr(app.catalog, "effective_digit_shortcuts", lambda form: {1: "manualShowcase"})
    app._digit_pressed(1)
    assert not click_timer.isActive()
    click_timer.start(1000)
    app._begin_drag()
    assert not click_timer.isActive()


def test_disabling_wander_during_showcase_cancels_playback(burst_app):
    app, _, _, _ = burst_app(location="left", wander=True)
    app.start_showcase()
    assert app._showcase_active
    app.dispatch_menu(MenuCommand("toggle", False, "wander_enabled"))
    assert not app._showcase_active
    assert app.wander_target is None and app._pending_playback is None
    assert app.timeline.action == "rest" and app.animation_timer.isActive()


@pytest.mark.parametrize("hidden_deadline", [False, True])
def test_wander_timer_gives_way_to_pressed_and_released_body_click(burst_app, qtbot, monkeypatch, hidden_deadline):
    app, _, _, _ = burst_app(location="center", wander=True)
    pet = app.primary_instance
    plan = Mock(return_value=False)
    monkeypatch.setattr(pet.motion, "plan", plan)
    trigger = Mock()
    monkeypatch.setattr(pet, "trigger_action", trigger)
    if hidden_deadline:
        pet.window.hide()
        pet._wander_timeout()
        pet.window.show()
    point = pet.window._scaled_body_rect.center().toPoint()
    qtbot.mousePress(pet.window, Qt.MouseButton.LeftButton, pos=point)
    assert pet.window.body_click_pending
    if hidden_deadline:
        pet._resume_visible_playback()
    else:
        pet._wander_timeout()
    assert pet.wander_timer.isActive() and pet.wander_timer.interval() >= 25
    qtbot.mouseRelease(pet.window, Qt.MouseButton.LeftButton, pos=point)
    pet._wander_timeout()
    assert pet.window.body_click_pending and pet.wander_timer.interval() >= 25
    plan.assert_not_called()
    pet.window._single_click_timer.stop()
    pet.window._confirm_single_click()
    pet._wander_timeout()
    plan.assert_called_once()
    trigger.assert_called_once()
    assert trigger.call_args.kwargs["from_single_click"]


def test_wander_landing_does_not_offer_random_action_during_click(burst_app, qtbot, monkeypatch):
    app, clock, _, _ = burst_app(location="center", wander=True)
    app._settings = replace(app._settings, autonomous_actions_enabled=True)
    monkeypatch.setattr(app._rng, "random", lambda: 0.0)
    trigger = Mock()
    monkeypatch.setattr(app.primary_instance, "trigger_action", trigger)
    app._motion.target = app._pet_position()
    app._motion.action = "walkRight"
    qtbot.mouseClick(app.window, Qt.MouseButton.LeftButton, pos=app.window._scaled_body_rect.center().toPoint())
    app._playback.finish_wander(app, clock.now, app.wander_target)
    trigger.assert_not_called()
    assert app.window.body_click_pending and app.wander_timer.isActive()
    app.window._single_click_timer.stop()
    app.window._confirm_single_click()
    trigger.assert_called_once()
    assert trigger.call_args.kwargs["from_single_click"]


@pytest.mark.parametrize(
    "action, autonomous, voice_busy, expected",
    (
        ("walkRight", True, False, True),
        ("walkRight", False, False, False),
        ("walkRight", True, True, False),
        ("dashRight", True, False, False),
    ),
)
def test_finish_wander_settles_idle_before_eligible_followup(
    burst_app, monkeypatch, action, autonomous, voice_busy, expected,
):
    app, clock, _, _ = burst_app(location="center", wander=True)
    app._settings = replace(app._settings, autonomous_actions_enabled=autonomous)
    monkeypatch.setattr(type(app.voice), "busy", property(lambda self: voice_busy))
    monkeypatch.setattr(app._rng, "random", lambda: 0.1)
    app._motion.target = app._pet_position()
    app._motion.action = action
    app._playback.start(action, clock.now)
    app._show_action_frame(action, 0, synchronous=True)
    triggered = []
    monkeypatch.setattr(
        app, "trigger_action",
        lambda _, *, manual: triggered.append((app.window.current_frame.identity[1:4:2], manual)),
    )
    app._playback.finish_wander(app, clock.now, app.wander_target)

    assert app.window.current_frame.identity[1:4:2] == ("rest", 0)
    assert app.wander_target is None
    assert triggered == ([(("rest", 0), False)] if expected else [])


def test_action_sound_clears_ducking_on_completion_stop_and_failed_start(burst_app, monkeypatch):
    class Effect(QObject):
        Loop = QSoundEffect.Loop
        Status = QSoundEffect.Status
        playingChanged = Signal()
        statusChanged = Signal()
        fail = False

        def __init__(self, parent):
            super().__init__(parent)
            self.playing = False
            self.current_status = self.Status.Ready

        def setSource(self, url):
            pass

        def setVolume(self, volume):
            pass

        def setLoopCount(self, count):
            pass

        def play(self):
            if not self.fail and self.current_status == self.Status.Ready:
                self.playing = True
                self.playingChanged.emit()

        def stop(self):
            if self.playing:
                self.playing = False
                self.playingChanged.emit()

        def status(self):
            return self.current_status

        def isPlaying(self):
            return self.playing

    app, _, _, _ = burst_app(location="left")
    monkeypatch.setattr(audio_player, "QSoundEffect", Effect)
    player = app._audio_player
    monkeypatch.setattr(player, "play", audio_player.ActionAudioPlayer.play.__get__(player))
    monkeypatch.setattr(player, "_backend_available", True)
    duck = Mock()
    monkeypatch.setattr(app.music, "set_ducked", duck)

    app._on_timeline_action_started("dashRight")
    assert app._sounding_action == "dashRight"
    duck.assert_called_with(True)
    effect = player._active_wav
    effect.stop()
    assert app._sounding_action is None
    duck.assert_called_with(False)

    effect.current_status = effect.Status.Loading
    app._on_timeline_action_started("dashRight")
    effect.current_status = effect.Status.Ready
    effect.statusChanged.emit()
    assert app._sounding_action == "dashRight"
    effect.play()
    effect.stop()
    assert app._sounding_action is None

    app._on_timeline_action_started("dashRight")
    app._on_timeline_action_started("dashLeft")
    effect.playingChanged.emit()
    assert app._sounding_action == "dashLeft"
    app._begin_drag()
    assert app._sounding_action is None and player._active_wav is None
    duck.assert_called_with(False)

    effect.fail = True
    app._on_timeline_action_started("dashRight")
    assert app._sounding_action is None and player._active_wav is None
    duck.assert_called_with(False)


def test_autonomous_burst_holds_last_frame_and_arrives(burst_app, monkeypatch, qtbot):
    app, clock, _, pending = burst_app(wander=True)
    monkeypatch.setattr(app._rng, "randint", lambda lower, upper: upper)
    monkeypatch.setattr(app._rng, "random", lambda: 1.0)
    app.begin_wander()
    _complete(app, pending[0])
    spec = app.catalog.spec("dashLeft")
    final_frame = spec.frame_count - 1
    target = app.wander_target
    assert target is not None
    start = app.timeline.started_ms
    shown = Mock(wraps=app._show_frame)
    monkeypatch.setattr(app, "_show_frame", shown)

    for elapsed in (spec.cycle_ms, spec.cycle_ms + spec.hold_ms - 4):
        clock.tick(start + elapsed)
        qtbot.waitUntil(lambda: app.window.current_frame.identity[1:4:2] == ("dashLeft", final_frame))
        assert app.wander_target == target
        assert app._pet_position() == Point(round(target.x), round(target.y))
    clock.tick(start + spec.cycle_ms + spec.hold_ms)

    burst_frames = [
        frame.identity[3] for (frame,), _ in shown.call_args_list
        if frame.identity[1] == "dashLeft"
    ]
    assert burst_frames == [final_frame] * 3
    assert app.wander_target is None
    assert app._pet_position() == Point(round(target.x), round(target.y))
    assert app.window.current_frame.identity[1:4:2] == ("rest", 0)


def test_single_shot_deadline_snaps_early_and_static_gaze_sleeps(burst_app, monkeypatch):
    app, clock, _, _ = burst_app()
    assert app.animation_timer.isSingleShot()
    assert app.animation_timer.timerType() == Qt.TimerType.PreciseTimer
    app._animation_deadline = 17
    tick = Mock()
    monkeypatch.setattr(app._playback, "tick", tick)
    app._fixed_look_degrees = 90
    clock.tick(16)
    tick.assert_called_once_with(app, 17)
    assert app.animation_timer.interval() == 251


def test_frame_and_move_share_geometry_commit_and_dpr_rasterizes(burst_app, monkeypatch, qtbot):
    app, _, _, _ = burst_app()
    window = app.window
    geometry = Mock(wraps=window.setGeometry)
    monkeypatch.setattr(window, "setGeometry", geometry)
    frame = window.current_frame
    with window.presentation_tick():
        window.set_frame(frame, 150)
        window.move_pet(QPointF(300, 145))
        geometry.assert_not_called()
    geometry.assert_called_once()
    assert window.pet_position() == QPointF(300, 145)
    previous = window._scaled_image
    monkeypatch.setattr(window, "devicePixelRatioF", lambda: 2.0)
    window.event(QEvent(QEvent.Type.DevicePixelRatioChange))
    assert window.current_frame is frame
    assert window._scaled_image is previous
    qtbot.waitUntil(lambda: window._scaled_image.devicePixelRatio() == 2.0)
    assert window.current_frame.identity == frame.identity


def test_slow_shallow_wander_accumulates_fractional_pixels(burst_app, monkeypatch):
    app, clock, _, _ = burst_app(location="center", wander=True)
    start = app._pet_position()
    motion = app._motion
    motion.target = Point(start.x + 100, start.y + 10)
    motion.area = AREA
    motion.action = "walkRight"
    motion.direction = 1
    motion.phase = "travel"
    monkeypatch.setattr("shiyi_desktop_pet.wander_motion.movement_speed", lambda app: 10.0)
    for tick in range(1, 61):
        clock.tick(round(tick * 1000 / 60))
    assert app._pet_position() == Point(start.x + 10, start.y + 1)
    assert motion.position.x == pytest.approx(start.x + 10 / (1.01 ** 0.5))


def test_gaze_timer_follows_both_input_settings(burst_app):
    app, *_ = burst_app()
    app.dispatch_menu(MenuCommand("toggle", False, "hover_digits_enabled"))
    assert not app.gaze_timer.isActive()
    app.dispatch_menu(MenuCommand("toggle", True, "gaze_enabled"))
    assert app.gaze_timer.isActive()
    app.dispatch_menu(MenuCommand("toggle", False, "gaze_enabled"))
    assert not app.gaze_timer.isActive()
    app.dispatch_menu(MenuCommand("toggle", True, "hover_digits_enabled"))
    assert app.gaze_timer.isActive()


@pytest.mark.parametrize("cancellable", [False, True])
def test_pack_swap_waits_for_all_shared_workers_and_recovers_from_rollback(
    burst_app, qtbot, cancellable,
):
    from concurrent.futures import Future
    from threading import Event, Thread

    app, *_ = burst_app()
    manifest_path = app.catalog.manifest_path
    releases = (Event(), Event())
    handles = []
    changes = []
    app._voice_files.releaseRequested.connect(changes.append)
    result = Future()
    cancel = Event() if cancellable else None

    def swap():
        try:
            with app._voice_files.changing(manifest_path.parent, cancel) as change:
                assert all(barrier.is_set() for barrier in change.release_barriers)
                assert len(handles) == 2 and all(handle.closed for handle in handles)
                raise RuntimeError("swap failed")
        except BaseException as error:
            result.set_exception(error)

    worker = Thread(target=swap, daemon=True)
    try:
        for index, release in enumerate(releases):
            started = Event()

            def decode(started=started, release=release):
                with manifest_path.open("rb") as handle:
                    handles.append(handle)
                    started.set()
                    release.wait(10)

            app._preloader.request_lookahead(("pending", index), decode)
            assert started.wait(5)

        worker.start()
        qtbot.waitUntil(lambda: bool(changes))
        change, = changes
        barrier, = change.release_barriers
        assert not barrier.is_set()
        assert not app.animation_timer.isActive()
        assert app._pack_media_blocked(app.catalog.manifest_path)
        assert app.catalog._atlas_cache._pixel_count == 0

        releases[0].set()
        qtbot.waitUntil(lambda: handles[0].closed)
        assert not barrier.is_set() and not result.done()
        releases[1].set()
        with pytest.raises(RuntimeError, match="swap failed"):
            result.result(timeout=5)
        assert change.rolled_back and change.finished.is_set()
        qtbot.waitUntil(lambda: change not in app._pack_changes)
    finally:
        for release in releases:
            release.set()
        if worker.ident is not None:
            worker.join(timeout=5)

    assert app.animation_timer.isActive() and not app._pack_media_blocked(app.catalog.manifest_path)

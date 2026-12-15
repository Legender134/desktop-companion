"""Voice ownership across the application, pack filesystem, and both distribution tiers."""

from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from hashlib import sha256
from io import BytesIO
import json
from random import Random
from threading import Event, get_ident
from unittest.mock import Mock
import wave
from zipfile import ZipFile

import pytest
from PySide6.QtCore import QPoint, QRect, Qt
from PySide6.QtWidgets import QAbstractButton, QLabel, QSlider, QWidget

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry
from multiform_app_support import _multiform_definition
from pack_support import dynamic_manifest, write_fixture_atlases, write_manifest
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.hd_pack_service import HdPackEntry, download_and_install_hd_pack
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.models import ActionId
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.pet_store_service import CloudPackVariant, download_and_install_store_pack
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.tuning_catalog import TuningCatalog
from shiyi_desktop_pet.ui.slim_tray_menu import SlimTrayMenu
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoiceClipSelector, VoicePackDefinition
from shiyi_desktop_pet.voice_player import VoicePlayer


def wav_bytes():
    encoded = BytesIO()
    with wave.open(encoded, "wb") as stream:
        stream.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
        stream.writeframes(bytes(16_000))
    return encoded.getvalue()


def voice_fixture(root, pet_id="speaker", *, talking=True, ratio=1.0):
    manifest = dynamic_manifest(pet_id)
    manifest["pixelRatio"] = ratio
    form = manifest["forms"]["default"]
    manifest["actions"]["hello"]["autoplayWeight"] = 0
    clip = {"id": "line", "file": "voice_line.wav", "text": "你好。", "category": "greeting",
            "durationMs": 1_000, "actions": ["hello"], "triggers": ["interaction", "greeting"]}
    voice = {"schemaVersion": 1, "clips": [clip]}
    if talking:
        for action in ("talkGentle", "talkAlert", "talkPlayful"):
            manifest["actions"][action] = dict(manifest["actions"]["manualShowcase"],
                                               label=action, includeInShowcase=True)
            form["interactionActions"].append(action)
        form["speakingAction"] = "talkGentle"
        manifest["actions"]["talkAlert"]["speakingOnly"] = True
        manifest["actions"]["talkAlert"]["autoplayWeight"] = 9
        voice["speakingActions"] = {"categories": {"greeting": "talkPlayful"}}
        manifest["digitShortcuts"] = {"1": "talkGentle", "2": "talkAlert", "3": "talkPlayful", "4": "hello"}
    directory = write_manifest(root, manifest)
    write_fixture_atlases(directory, manifest)
    (directory / "voice.json").write_text(json.dumps(voice, ensure_ascii=False), encoding="utf-8")
    (directory / "voice_line.wav").write_bytes(wav_bytes())
    return directory


@pytest.fixture
def create_app(qapp):
    instances = []

    def create(registry, *, pet_id="speaker", **settings):
        store = MemorySettingsStore(replace(
            AppSettings(), pet_id=pet_id, gaze_enabled=False, **settings,
        ))
        player = Mock(spec=VoicePlayer)
        player.play.return_value = 7
        app = DesktopPetApplication(
            qapp, settings_store=store, startup_manager=FakeStartup(), pet_registry=registry,
            hook_factory=FakeHook, tray_factory=FakeTray, voice_player=player,
            audio_player=Mock(spec=ActionAudioPlayer), auto_check_updates=False,
        )
        instances.append(app)
        app.start(startup=True)
        app.animation_timer.stop()
        app.gaze_timer.stop()
        return app, player, store

    yield create
    for app in instances:
        app.shutdown()


def test_voice_owns_only_the_talking_frames_and_repeats_past_the_authored_end(tmp_path, create_app, qtbot):
    voice_fixture(tmp_path)
    app, player, _ = create_app(PetRegistry(tmp_path, None), voice_autoplay_enabled=False)
    now = [100]
    app._now_ms = lambda: now[0]
    owner = (app.behavior.mode, app.timeline.action, app.timeline.started_ms)
    app._audio_player.reset_mock()
    # Standalone speech while standing idle cleanly owns the speaking animation.
    app.dispatch_menu(MenuCommand("speak", "greeting", "category"))
    assert app.voice.busy
    assert app._playback.speaking_action == "talkPlayful"
    spec = app.catalog.spec("talkPlayful")
    for elapsed in (0, 140, spec.cycle_ms, 2 * spec.cycle_ms + 140):
        now[0] = 100 + elapsed
        app._animation_tick()
        expected = app.catalog.frame_request_key(
            "talkPlayful", spec.frame_index_at(elapsed)
        )
        qtbot.waitUntil(lambda: app.window.current_frame.identity == expected)
        assert (app.behavior.mode, app.timeline.action, app.timeline.started_ms) == owner
    player.play.call_args.kwargs["on_finished"](7, True)
    assert not app.voice.busy and app._playback.speaking_action is None
    app._animation_tick()
    qtbot.waitUntil(lambda: app.window.current_frame.identity[1] == "rest")
    assert not app._audio_player.mock_calls
    reserved = {"talkGentle", "talkAlert", "talkPlayful"}
    for manual in (True, False):
        allowed = dict(app._playback._interaction_weights(app, manual=manual))
        assert allowed["hello"] == 1 and reserved.isdisjoint(allowed)
    assert reserved.isdisjoint(app.catalog.showcase_actions())
    assert reserved.isdisjoint(app.catalog.hotkey_action(n) for n in range(10))
    assert {app._choose_random_action() for _ in range(20)}.isdisjoint(reserved)
    tuning = TuningCatalog(app.pet_registry.snapshot.by_id("speaker"))
    assert tuning.defaults_for("default")["hello"] == 1
    assert reserved.isdisjoint(key for row in tuning.rows for key in row.ids)


def test_talking_art_does_not_hijack_active_action_or_movement_and_retires_cleanly(
    tmp_path, create_app, qtbot, monkeypatch,
):
    voice_fixture(tmp_path)
    app, player, _ = create_app(PetRegistry(tmp_path, None), voice_autoplay_enabled=True)
    now = [100]
    app._now_ms = lambda: now[0]
    move = Mock(return_value=0)
    monkeypatch.setattr(app._motion, "advance_horizontal_move", move)

    # 1. Action-bound interaction voice plays audio + subtitle WITHOUT hijacking the action visual.
    app.trigger_action("hello")
    qtbot.waitUntil(lambda: app.timeline.action == "hello")
    assert app.voice.busy
    assert app._playback.speaking_action is None
    assert app.window.current_frame.identity[1] == "hello"

    # 2. Speaking during movement keeps movement frames visible instead of sliding a standing pose.
    app.voice.release_media(reset_context=True)
    app.trigger_action("walkRight")
    qtbot.waitUntil(lambda: app.timeline.action == "walkRight")
    app.dispatch_menu(MenuCommand("speak"))
    now[0] += 32
    app._animation_tick()
    assert move.call_count == 1 and app.window.current_frame.identity[1] == "walkRight"
    assert app.voice.busy and app._playback.speaking_action is None
    now[0] += app.catalog.spec("walkRight").cycle_ms
    app._animation_tick()
    assert app.current_action == "rest" and app.voice.busy

    # 3. Starting an explicit action while idle speaking visual is active retires speaking visual cleanly
    #    while letting the ongoing voice audio finish without being cut off.
    app.voice.release_media(reset_context=True)
    app.dispatch_menu(MenuCommand("speak", "greeting", "category"))
    assert app._playback.speaking_action == "talkPlayful"
    app.trigger_action("hello")
    assert app._playback.speaking_action is None
    assert app.window.current_frame.identity[1] == "hello"
    assert app.voice.busy


def test_speech_envelope_pauses_mouth_during_real_silence_gaps(tmp_path, create_app, qtbot, monkeypatch):
    import math
    import struct

    directory = voice_fixture(tmp_path)
    # Build a 1.0s 8kHz PCM16 WAV: 0.0-0.3s voice tone, 0.3-0.7s silence pause, 0.7-1.0s voice tone.
    buf = BytesIO()
    with wave.open(buf, "wb") as stream:
        stream.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
        frames = bytearray()
        for i in range(8_000):
            t = i / 8_000.0
            sample = int(16_000 * math.sin(2.0 * math.pi * 440.0 * t)) if (t < 0.30 or t >= 0.70) else 0
            frames += struct.pack("<h", sample)
        stream.writeframes(bytes(frames))
    (directory / "voice_line.wav").write_bytes(buf.getvalue())

    app, _, _ = create_app(PetRegistry(tmp_path, None), voice_autoplay_enabled=False)
    now = [1_000]
    app._now_ms = lambda: now[0]
    from shiyi_desktop_pet import voice_envelope

    started, release = Event(), Event()
    gui_thread = get_ident()
    load_envelope = voice_envelope.load_speech_envelope

    def blocked_load(path):
        assert get_ident() != gui_thread
        started.set()
        assert release.wait(5)
        return load_envelope(path)

    monkeypatch.setattr(voice_envelope, "load_speech_envelope", blocked_load)
    try:
        app.dispatch_menu(MenuCommand("speak", "line"))
        assert started.wait(2) and app.voice.busy
        assert app.voice.speech_visual_state(app.voice.utterance_id, 1_200) == (True, 200)
        envelope_job = app.voice._utterance.envelope_job
    finally:
        release.set()
    qtbot.waitUntil(envelope_job.done)
    assert app._playback.speaking_action == "talkPlayful"

    # Active segment (t=200ms): mouth is actively animating past frame 0.
    now[0] = 1_200
    mouth_active, active_ms = app.voice.speech_visual_state(app.voice.utterance_id, now[0])
    assert mouth_active is True and active_ms >= 150
    app._animation_tick()
    assert app.window.current_frame.identity[1] == "talkPlayful"

    # Silent clause pause (t=500ms): mouth closes cleanly to resting frame 0.
    now[0] = 1_500
    mouth_active, paused_ms = app.voice.speech_visual_state(app.voice.utterance_id, now[0])
    assert mouth_active is False
    app._animation_tick()
    assert app.window.current_frame.identity == app.catalog.rendered_frame("talkPlayful", 0).identity

    # Resumed speech (t=850ms): mouth resumes smoothly without jumping through silence.
    now[0] = 1_850
    mouth_active, resumed_ms = app.voice.speech_visual_state(app.voice.utterance_id, now[0])
    assert mouth_active is True and resumed_ms > paused_ms and resumed_ms < 600


def test_random_request_with_only_speech_reserved_art_is_a_noop(tmp_path, create_app):
    directory = voice_fixture(tmp_path)
    manifest = json.loads((directory / "pet.json").read_bytes())
    manifest["actions"]["rest"]["speakingOnly"] = True
    manifest["forms"]["default"]["interactionActions"] = ["talkGentle", "talkAlert", "talkPlayful"]
    (directory / "pet.json").write_text(json.dumps(manifest))
    app, _, _ = create_app(PetRegistry(tmp_path, None))
    assert app._choose_random_action() is None
    app.trigger_action(ActionId.RANDOM)
    assert app.behavior.current_action is None and not app.voice.busy


def test_confirmed_click_replaces_speech_during_cooldown_and_keeps_random_action(
    tmp_path, create_app, qtbot, monkeypatch,
):
    definition = _multiform_definition(tmp_path)
    pack = VoicePackDefinition(tmp_path / "voice.json", tuple(
        VoiceClipDefinition(name, tmp_path / f"voice_{name}.wav", name, "greeting", 1_000,
                            actions=("spell",), triggers=("interaction",))
        for name in ("first", "second")
    ))
    app, player, store = create_app(_StaticPetRegistry(replace(definition, voice_pack=pack)),
                                    pet_id=definition.pet_id)
    monkeypatch.setattr(app, "_now_ms", lambda: 1_000)

    def click_body():
        point = app.window.mapFromGlobal(app.window.body_global_rect().center().toPoint())
        assert app.window.body_hit_test(point)
        with qtbot.waitSignal(app.window.action_requested, timeout=app.qapp.doubleClickInterval() + 1_000) as signal:
            qtbot.mouseClick(app.window, Qt.MouseButton.LeftButton, pos=point)
        assert signal.args == [ActionId.RANDOM]

    app.dispatch_menu(MenuCommand("speak", {"clip_id": "first"}))
    player.play.call_args.kwargs["on_finished"](7, True)
    assert not app._speak(trigger="interaction", action="spell", autoplay=True)

    click_body()
    qtbot.waitUntil(lambda: app.timeline.action == "spell")
    assert app.timeline.action == "spell" and player.play.call_count == 2
    assert player.play.call_args.args[0].stem == "voice_second"
    prior_finished = player.play.call_args.kwargs["on_finished"]
    app.dispatch_menu(MenuCommand("toggle", False, "voice_autoplay_enabled"))
    click_body()
    assert player.play.call_count == 3 and player.play.call_args.args[0].stem == "voice_first"
    prior_finished(7, True)
    assert app.voice.busy

    # Defer the selected action's atlas just as the HD path can. By the time it
    # starts the voice channel is idle and even the autoplay cooldown is clear.
    app.dispatch_menu(MenuCommand("toggle", True, "voice_autoplay_enabled"))
    app.dispatch_menu(MenuCommand("toggle", False, "voice_on_click_enabled"))
    assert store.saved[-1].voice_on_click_enabled is False
    app.voice.release_media(reset_context=True)
    starts = []
    with monkeypatch.context() as patch:
        patch.setattr(app, "_start_when_ready", lambda action, owner, start: starts.append(start))
        click_body()
    start, = starts
    start()
    assert app.timeline.action == "spell" and not app.voice.busy and player.play.call_count == 3
    app.trigger_action("spell")
    assert player.play.call_count == 4


def test_multiform_popover_and_tray_put_voice_commands_in_reach(repo_root, create_app, qapp, qtbot):
    registry = PetRegistry(repo_root / "src" / "shiyi_desktop_pet" / "resources" / "pets", None)
    app, player, _ = create_app(registry, pet_id="ziling")
    body = app.window.mapFromGlobal(app.window.body_global_rect().center().toPoint())
    assert app.window.body_hit_test(body)
    qtbot.mouseClick(app.window, Qt.MouseButton.RightButton, pos=body)
    popover = app.ui.popover
    qapp.processEvents()
    player.play.assert_not_called()
    viewport = popover.scroll.viewport()
    assert popover.scroll.verticalScrollBar().value() == 0
    boxes = {}
    for name in ("random", "showcase", "speak", "voice_enabled", "voice_subtitles_enabled"):
        button, = popover.findChildren(QAbstractButton, name)
        boxes[name] = QRect(button.mapTo(viewport, QPoint()), button.size())
        assert button.isVisible() and viewport.rect().contains(boxes[name]), name
    assert boxes["random"].center().y() == boxes["showcase"].center().y() == boxes["speak"].center().y()
    assert boxes["speak"].bottom() < boxes["voice_enabled"].top()
    popover.findChild(QAbstractButton, "speak").click()
    assert player.play.call_count == 1
    popover.close()

    tray = SlimTrayMenu(app.ui, app.window)
    actions = {action.text(): action for action in tray.actions() if action.isVisible()}
    actions["说句话"].trigger()
    assert player.play.call_count == 2
    toggle = actions["角色语音"]
    assert toggle.isCheckable() and toggle.isChecked()
    toggle.trigger()
    assert not app.settings.voice_enabled
    app.dispatch_menu(MenuCommand("pet", "shiyi"))
    tray.refresh()
    assert not toggle.isVisible() and not actions["说句话"].isVisible()


def test_click_line_continues_through_its_own_rooftop_entrance(repo_root, create_app, monkeypatch):
    directory = repo_root / "src" / "shiyi_desktop_pet" / "resources" / "pets" / "nangongwan"
    pet = PetRegistry._load_definition(directory, is_bundled=False)
    line = next(clip for clip in pet.voice_pack.clips if clip.id == "host_the_assembly")
    pet = replace(pet, voice_pack=replace(pet.voice_pack, clips=(line,)))
    app, player, _ = create_app(_StaticPetRegistry(pet), pet_id=pet.pet_id, form_switch_mode="instant")
    clock = [1_000]
    monkeypatch.setattr(app, "_now_ms", lambda: clock[0])
    monkeypatch.setattr(app._playback, "choose_random_action", lambda app, *, manual: "moonlitChestnut")
    app.window._single_click_timer.timeout.emit()
    token = app.voice.utterance_id
    assert app.timeline.action == "moonlitChestnut" and app.voice.busy
    player.release_media.reset_mock()

    entrance_ms = app.catalog.spec("moonlitChestnut").cycle_ms
    assert entrance_ms < line.duration_ms
    clock[0] += entrance_ms + 1
    app._animation_tick()
    assert app._current_form() == "moonlitRooftop"
    assert app.voice.busy and app.voice.utterance_id == token and player.play.call_count == 1
    player.release_media.assert_not_called()

    app.dispatch_menu(MenuCommand("form", pet.default_form))
    assert app._current_form() == pet.default_form and not app.voice.busy
    player.release_media.assert_called_once()


def test_voice_settings_at_top_of_both_hub_pages_and_follow_selected_target(tmp_path, create_app, qapp):
    voice_fixture(tmp_path)
    silent = dynamic_manifest("silent")
    write_fixture_atlases(write_manifest(tmp_path, silent), silent)
    app, player, _ = create_app(PetRegistry(tmp_path, None))
    hub = app.ui.open_hub("behavior")
    hub.resize(hub.minimumSize())
    qapp.processEvents()
    page = hub.page
    viewport = hub.scroll.viewport()
    labels = {label.text(): label for label in page.findChildren(QLabel)}
    slider = page.findChild(QSlider, "voice_volume")
    assert slider.orientation() == Qt.Orientation.Horizontal and (slider.minimum(), slider.maximum()) == (0, 100)
    for key in ("voice_enabled", "voice_on_click_enabled", "voice_subtitles_enabled", "voice_autoplay_enabled",
                "voice_preview"):
        button = page.findChild(QAbstractButton, key)
        assert button.isVisible() and viewport.rect().contains(QRect(button.mapTo(viewport, QPoint()), button.size()))
    assert labels["角色语音"].mapTo(page, QPoint()).y() < slider.mapTo(page, QPoint()).y()
    assert slider.mapTo(page, QPoint()).y() < labels["漫游与移动"].mapTo(page, QPoint()).y()
    page.findChild(QAbstractButton, "voice_on_click_enabled").click()
    assert not app.settings.voice_on_click_enabled

    hub.show_page("full_settings")
    qapp.processEvents()
    page = hub.page
    bar = page.findChild(QWidget, "tuningVoiceBar")
    header = page.findChild(QWidget, "tuningTarget")
    assert page.layout().indexOf(bar) == page.layout().indexOf(header) + 1
    assert bar.isVisible() and viewport.rect().contains(QRect(bar.mapTo(viewport, QPoint()), bar.size()))
    for key in ("voice_enabled", "voice_on_click_enabled", "voice_subtitles_enabled"):
        assert bar.findChild(QAbstractButton, key).isChecked() == getattr(app.settings, key)
    bar.findChild(QAbstractButton, "voice_on_click_enabled").click()
    assert app.settings.voice_on_click_enabled
    bar.findChild(QAbstractButton, "voice_preview").click()
    assert player.play.call_count == 1
    app.dispatch_menu(MenuCommand("voice_volume", 0.36))
    assert "36%" in bar.findChild(QLabel, "tuningVoiceVolume").text()
    page.choose_target("silent")
    assert not bar.isVisible()
    app.dispatch_menu(MenuCommand("pet", "silent"))
    page.choose_target("speaker")
    assert bar.isVisible() and app.catalog.pet_id == "silent"
    assert bar.findChild(QAbstractButton, "voice_enabled").isEnabled()
    hub.show_page("behavior")
    assert hub.page.findChild(QAbstractButton, "voice_enabled") is None


def test_audio_and_subtitles_leave_untagged_idle_and_underlying_action_alone(tmp_path, create_app, qtbot):
    voice_fixture(tmp_path, talking=False)
    app, player, _ = create_app(PetRegistry(tmp_path, None))
    before = (app.window.current_frame, app.timeline.action, app.timeline.started_ms)
    app.dispatch_menu(MenuCommand("speak", {"clip_id": "line"}))
    assert app.voice.busy and app._playback.speaking_action is None
    assert (app.window.current_frame, app.timeline.action, app.timeline.started_ms) == before
    player.play.call_args.kwargs["on_finished"](7, True)
    app.trigger_action("hello")
    qtbot.waitUntil(lambda: app.timeline.action == "hello")
    assert player.play.call_count == 1  # Manual speech also starts the pack's autoplay cooldown.
    app.voice.release_media(reset_context=True)
    app.trigger_action("hello")
    assert player.play.call_count == 2 and app.timeline.action == "hello"
    app._begin_drag()
    assert not app.voice.busy
    app.dispatch_menu(MenuCommand("speak"))
    assert player.play.call_count == 2


def test_failed_pet_switch_keeps_active_voice_and_committed_switch_releases_it(tmp_path, create_app, monkeypatch, qtbot):
    voice_fixture(tmp_path)
    voice_fixture(tmp_path, "other")
    app, player, store = create_app(PetRegistry(tmp_path, None))
    app._now_ms = lambda: 100
    app.dispatch_menu(MenuCommand("speak"))
    qtbot.waitUntil(lambda: app.window.current_frame.identity[1] == "talkPlayful")
    old_token, old_frame = app.voice.utterance_id, app.window.current_frame
    player.release_media.reset_mock()
    with monkeypatch.context() as change:
        change.setattr(store, "save", Mock(side_effect=OSError("settings busy")))
        with pytest.raises(OSError, match="settings busy"):
            app.dispatch_menu(MenuCommand("pet", "other"))
    assert app.voice.busy and app.voice.utterance_id == old_token
    assert app.window.current_frame is old_frame and app._playback.speaking_action == "talkPlayful"
    player.release_media.assert_not_called()
    app.dispatch_menu(MenuCommand("pet", "other"))
    assert app.catalog.pet_id == "other" and not app.voice.busy
    player.release_media.assert_called_once()
    assert app._playback.speaking_action is None


def test_committed_form_change_releases_the_old_utterance(tmp_path, create_app):
    definition = _multiform_definition(tmp_path)
    voice = VoicePackDefinition(tmp_path / "voice.json", (
        VoiceClipDefinition("hello", tmp_path / "voice_hello.wav", "你好。", "hello", 2_000),
    ))
    definition = replace(definition, voice_pack=voice)
    app, player, _ = create_app(_StaticPetRegistry(definition), pet_id=definition.pet_id,
                                form_switch_mode="instant")
    app.dispatch_menu(MenuCommand("speak"))
    player.release_media.reset_mock()
    app.dispatch_menu(MenuCommand("form", "whiteFox"))
    assert app._current_form() == "whiteFox" and not app.voice.busy
    player.release_media.assert_called_once()


def test_hd_preference_and_voice_commit_only_after_the_new_tier_is_ready(tmp_path, create_app, monkeypatch):
    standard, hd = tmp_path / "standard", tmp_path / "hd"
    voice_fixture(standard)
    high = voice_fixture(hd, ratio=2.0)
    app, player, store = create_app(PetRegistry(standard, None, hd_root=hd))
    app.dispatch_menu(MenuCommand("speak"))
    old_catalog = app.catalog
    player.release_media.reset_mock()
    wav = high / "voice_line.wav"
    valid = wav.read_bytes()
    wav.write_bytes(b"corrupt")
    with pytest.raises(ValueError, match="资源版本"):
        app.dispatch_menu(MenuCommand("hd_pack_mode", True, "speaker"))
    wav.write_bytes(valid)
    with monkeypatch.context() as patch:
        patch.setattr(store, "save", Mock(side_effect=OSError("settings busy")))
        with pytest.raises(OSError, match="settings busy"):
            app.dispatch_menu(MenuCommand("hd_pack_mode", True, "speaker"))
    assert app.catalog is old_catalog and app.voice.busy and not app.settings.hd_pack_pets
    assert not store.saved
    player.release_media.assert_not_called()
    app.dispatch_menu(MenuCommand("hd_pack_mode", True, "speaker"))
    assert app.catalog.is_hd_pack and app.settings.hd_pack_pets == {"speaker"}
    assert not app.voice.busy
    player.release_media.assert_called_once()
    app.dispatch_menu(MenuCommand("speak"))
    app.dispatch_menu(MenuCommand("hd_pack_remove", target="speaker"))
    assert not app.catalog.is_hd_pack and not app.voice.busy and not high.exists()


@pytest.mark.parametrize("tier", ["standard", "hd"])
def test_verified_replacement_releases_active_file_on_gui_before_rename(
    tmp_path, qtbot, create_app, exclusive_read_lock, tier,
):
    pets = tmp_path / "installed"
    directory = voice_fixture(pets)
    package = BytesIO()
    with ZipFile(package, "w") as archive:
        for file in directory.iterdir():
            if file.name == "voice.json":
                sidecar = json.loads(file.read_bytes())
                sidecar["clips"][0]["text"] = "新包台词。"
                archive.writestr("speaker/voice.json", json.dumps(sidecar))
            else:
                archive.write(file, "speaker/" + file.name)
    payload = package.getvalue()
    metadata = dict(download_url="https://example.invalid/speaker.zip",
                    sha256=sha256(payload).hexdigest(), size_bytes=len(payload))
    app, player, _ = create_app(PetRegistry(pets, None))
    # The fake player holds the media handle throughout speech, including during envelope analysis.
    locked = exclusive_read_lock(directory / "voice_line.wav")
    locked.__enter__()
    app.dispatch_menu(MenuCommand("speak"))
    threads = []

    def release():
        if not threads:
            threads.append(get_ident())
            locked.__exit__(None, None, None)
            # A Qt event or manual request while the old directory is reserved cannot reopen the WAV.
            assert not app._speak()

    player.release_media.side_effect = release
    gui_thread = get_ident()
    kwargs = {"file_access": app._voice_files, "opener": lambda *a, **kw: BytesIO(payload)}
    with ThreadPoolExecutor(max_workers=1) as executor:
        if tier == "standard":
            job = executor.submit(download_and_install_store_pack, "speaker",
                                  CloudPackVariant(tier=tier, **metadata), pets, **kwargs)
        else:
            job = executor.submit(download_and_install_hd_pack,
                                  HdPackEntry("speaker", "Speaker", **metadata), pets, **kwargs)
        qtbot.waitUntil(job.done, timeout=10_000)
        assert job.result() == directory
    assert threads == [gui_thread] and not app.voice.busy
    assert not app._speak()  # The old catalog must not play against newly published bytes.
    with pytest.raises(OSError, match="retry"), app._voice_files.changing(directory, None):
        raise OSError("retry failed before replacement")
    assert not app._speak()  # Rolling back a retry leaves the first replacement awaiting refresh.
    app.dispatch_menu(MenuCommand("refresh_pets"))
    assert app.catalog.voice_pack.clips[0].text == "新包台词。"
    with pytest.raises(OSError, match="retry"), app._voice_files.changing(directory, None):
        raise OSError("retry failed before replacement")
    assert app._speak()


def test_importer_and_both_builders_verify_the_declared_bytes(tmp_path, monkeypatch):
    from tools import build_hd_packs as hd
    from tools import build_pet_store_packs as standard
    from tools.import_voice_library import import_voice_library

    pet_id = "songyu"
    manifest = dynamic_manifest(pet_id)
    pets = tmp_path / "package" / "resources" / "pets"
    directory = write_manifest(pets, manifest)
    write_fixture_atlases(directory, manifest)
    clean = tmp_path / "original.wav"
    clean.write_bytes(wav_bytes())
    digest = sha256(clean.read_bytes()).hexdigest()
    approved = {"pet_id": pet_id, "clip_id": "hello", "text": "你好。", "category": "greeting",
                "ear_qa_status": "passed_round2", "clean_path": clean.name,
                "suggested_actions": ["hello"], "qa": {"clean": {"sha256": digest}}}
    catalog = tmp_path / "voice_catalog.json"
    catalog.write_text(json.dumps({"clips": [dict(approved, qa={"clean": {"sha256": "0" * 64}})]}))
    with pytest.raises(ValueError, match="SHA-256"):
        import_voice_library(catalog, directory)
    assert not list(directory.glob("voice*"))
    catalog.write_text(json.dumps({"clips": [approved, dict(approved, clip_id="unapproved",
                                                            ear_qa_status="pending")]}))
    assert import_voice_library(catalog, directory) == import_voice_library(catalog, directory) == 1
    (directory / "voice_unapproved.wav").write_bytes(clean.read_bytes())

    monkeypatch.setattr(standard, "PACKAGE", tmp_path / "package")
    monkeypatch.setattr(standard, "SOURCE_PETS", pets)
    standard_out = tmp_path / "standard"
    result = standard.build_catalog([pet_id], standard_out)
    standard_zip = standard_out / result["pets"][0]["variants"]["standard"]["filename"]
    monkeypatch.setattr(hd, "REPO_ROOT", tmp_path)
    manifest["pixelRatio"] = hd.HD_PROFILES[pet_id]["pixel_ratio"]
    (directory / "pet.json").write_text(json.dumps(manifest))
    hd_zip = tmp_path / "artifacts" / "hd-packs" / hd.package_hd_zip(pet_id, directory)["filename"]
    for path in (standard_zip, hd_zip):
        with ZipFile(path) as archive:
            assert sha256(archive.read(f"{pet_id}/voice_hello.wav")).hexdigest() == digest
            clips = json.loads(archive.read(f"{pet_id}/voice.json"))["clips"]
            assert [clip["id"] for clip in clips] == ["hello"]
            assert f"{pet_id}/voice_unapproved.wav" not in archive.namelist()

    # Catch a file that changes between validating the source and writing the ZIP.
    previous_archive = hd_zip.read_bytes()
    write_member = ZipFile.write

    def write_with_changed_wav(archive, filename, arcname, **kwargs):
        if arcname == f"{pet_id}/voice_hello.wav":
            return archive.writestr(arcname, b"bad wav", **kwargs)
        return write_member(archive, filename, arcname, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(ZipFile, "write", write_with_changed_wav)
        with pytest.raises(ValueError, match="WAVE"):
            hd.package_hd_zip(pet_id, directory)
    assert hd_zip.read_bytes() == previous_archive
    (directory / "voice_hello.wav").write_bytes(b"bad wav")
    with pytest.raises(ValueError, match="WAVE"):
        hd.package_hd_zip(pet_id, directory)
    with pytest.raises(ValueError, match="WAVE"):
        standard.build_catalog([pet_id], standard_out)


@pytest.mark.parametrize("pet_id, count", [("nangongwan", 17), ("songyu", 18), ("ziling", 17)])
def test_local_source_pets_have_complete_voice_libraries(repo_root, pet_id, count):
    pet = PetRegistry._load_definition(
        repo_root / "src" / "shiyi_desktop_pet" / "resources" / "pets" / pet_id, is_bundled=False,
    )
    assert pet.has_voice and len(pet.voice_pack.clips) == count
    for form in pet.forms:
        selector = VoiceClipSelector(rng=Random(7), history_size=count)
        offered = {
            selector.select(pet.voice_pack, form_id=form.key, action_id=form.representative_action, trigger="click").id
            for _ in range(count)
        }
        assert offered == {clip.id for clip in pet.voice_pack.clips}
    if pet_id == "nangongwan":
        assert all(action.audio_path is None for action in pet.actions)

def test_songyu_blow_tea_click_prioritizes_its_two_recordings(repo_root):
    pet = PetRegistry._load_definition(
        repo_root / "src" / "shiyi_desktop_pet" / "resources" / "pets" / "songyu", is_bundled=False,
    )
    selector = VoiceClipSelector(rng=Random(7))
    choices = [
        selector.select(pet.voice_pack, form_id=pet.default_form, action_id="blowTea", trigger="click").id
        for _ in range(3)
    ]
    assert set(choices[:2]) == {"made_progress", "got_along_well"}
    assert choices[2] not in choices[:2]


def test_subtitle_only_clicks_dispatch_one_matching_line_per_pet(tmp_path, create_app, monkeypatch):
    directory = voice_fixture(tmp_path, talking=False)
    manifest = directory / "voice.json"
    source = json.loads(manifest.read_text(encoding="utf-8"))
    source["clips"].append(source["clips"][0] | {
        "id": "other", "file": "voice_other.wav", "text": "另一条台词。",
        "actions": ["manualShowcase"], "weight": 100,
    })
    manifest.write_text(json.dumps(source, ensure_ascii=False), encoding="utf-8")
    (directory / "voice_other.wav").write_bytes(wav_bytes())
    app, player, _ = create_app(PetRegistry(tmp_path, None), voice_enabled=False,
                                voice_subtitles_enabled=True, autonomous_actions_enabled=False)
    first = app.primary_instance
    second = app.add_instance_for_testing("second", pet_id="speaker")
    first_bubble, second_bubble = Mock(), Mock()
    for pet, bubble in ((first, first_bubble), (second, second_bubble)):
        monkeypatch.setattr(pet.voice, "_bubble", bubble)
        initial_id = pet.voice.utterance_id
        pet.trigger_action("hello", from_single_click=True)
        assert pet.voice.utterance_id == initial_id + 1
        assert app.voice_arbitrator.active_grant.instance_id == pet.instance_id
        bubble.show_text.assert_called_once_with("你好。")
    assert not first.voice.busy and second.voice.busy
    first_bubble.show_text.assert_called_once()
    player.play.assert_not_called()


def test_bounded_mouth_animation_and_queued_preload(tmp_path, create_app, monkeypatch, qtbot):
    directory = voice_fixture(tmp_path)
    sidecar = directory / "voice.json"
    raw = json.loads(sidecar.read_text(encoding="utf-8"))
    raw["clips"][0].update(speechStartMs=100, speechEndMs=500)
    sidecar.write_text(json.dumps(raw), encoding="utf-8")
    app, _, _ = create_app(PetRegistry(tmp_path, None), voice_autoplay_enabled=False)
    now = [1000]
    app._now_ms = lambda: now[0]
    threads = []
    render = app._playback._render_speaking

    def record(*args):
        threads.append(get_ident())
        render(*args)

    monkeypatch.setattr(app._playback, "_render_speaking", record)
    monkeypatch.setattr(app.catalog, "needs_async_preload", lambda *args: True)
    app.dispatch_menu(MenuCommand("speak", "line"))
    assert not app._playback.speaking_action
    now[0] += 100
    app.voice._speech_timer.timeout.emit()
    qtbot.waitUntil(lambda: bool(threads) and app.window.current_frame.identity[1] == "talkPlayful")
    assert set(threads) == {get_ident()} and app.window.current_frame.identity[1] == "talkPlayful"
    assert app.animation_timer.isSingleShot()
    rows = []
    monkeypatch.setattr(app.catalog, "upcoming_rows_for_action",
                        lambda action, *args: rows.append(action) or ())
    now[0] += 200
    app._animation_tick()
    qtbot.waitUntil(lambda: {app.catalog.idle_action, "talkPlayful"}.issubset(rows))
    now[0] += 200
    app.voice._speech_timer.timeout.emit()
    assert not app._playback._voice_ready and app._playback.speaking_action is None and app.voice.busy

@pytest.mark.parametrize("explicit", [False, True])
def test_colab_voice_source_and_verified_archive(tmp_path, monkeypatch, explicit):
    from tools import colab_vfi60_build as colab

    monkeypatch.setattr(colab, "REPO_ROOT", tmp_path)
    root = tmp_path / ("external" if explicit else "src/shiyi_desktop_pet/resources/pets")
    source = voice_fixture(root, talking=False)
    target = write_manifest(tmp_path / "built", dynamic_manifest("speaker"))
    write_fixture_atlases(target, dynamic_manifest("speaker"))
    colab._copy_voice_assets("speaker", target, source if explicit else None)
    archive = tmp_path / "pack.zip"
    colab._write_hd_archive(PetRegistry._load_definition(target, is_bundled=False), archive)
    with ZipFile(archive) as zipped:
        for name in ("voice.json", "voice_line.wav"):
            assert zipped.read("speaker/" + name) == (source / name).read_bytes()


def test_voice_and_dedicated_audio_action_never_overlap_across_click_menu_and_manual_speak(tmp_path, create_app):
    directory = voice_fixture(tmp_path, talking=False)
    manifest = json.loads((directory / "pet.json").read_text(encoding="utf-8"))
    (directory / "audio_hello.wav").write_bytes(wav_bytes())
    manifest["actions"]["hello"]["audio"] = "audio_hello.wav"
    (directory / "pet.json").write_text(json.dumps(manifest, ensure_ascii=False), encoding="utf-8")

    app, player, _ = create_app(PetRegistry(tmp_path, None), voice_autoplay_enabled=True)
    now = [1_000]
    app._now_ms = lambda: now[0]
    app._audio_player.reset_mock()
    app._startup_media(lambda: app.catalog.rendered_frame("hello", 0))

    # 1. Single-click rolling a dedicated-audio action interrupts prior voice and suppresses click voice.
    app.dispatch_menu(MenuCommand("speak", "line"))
    assert app.voice.busy
    assert player.play.call_count == 1
    app.trigger_action("hello", from_single_click=True)
    assert app.timeline.action == "hello"
    app._audio_player.play.assert_called_once()
    assert app._sounding_action == "hello"
    assert not app.voice.busy
    assert player.play.call_count == 1

    # 2. Autoplay speech stays blocked while the dedicated-audio action is active on the timeline.
    assert not app._speak(trigger="interaction", action="hello", autoplay=True)
    assert player.play.call_count == 1

    # 3. Manual "说句话" during a dedicated-audio action stops the competing action SFX immediately.
    app.dispatch_menu(MenuCommand("speak", "line"))
    assert app.voice.busy
    assert app._sounding_action is None
    assert player.play.call_count == 2

    # 4. Triggering a dedicated-audio action from menu/hotkey while voice is speaking interrupts voice.
    app.trigger_action("hello", from_single_click=False)
    assert app._sounding_action == "hello"
    assert not app.voice.busy
    assert player.play.call_count == 2

    # 5. Even if SFX finishes (or slot is denied) while the dedicated-audio action is still on timeline,
    #    interaction autoplay remains blocked until returning to idle.
    app._on_action_audio_finished()
    assert app._sounding_action is None
    assert not app._speak(trigger="interaction", action="hello", autoplay=True)
    app._playback.resume_base(app)
    app.voice.release_media(reset_context=True)
    assert app._speak(trigger="greeting", autoplay=True)
    assert player.play.call_count == 3

    # 6. Music pause/restore (_reconcile_action_audio) never bumps _timeline_serial or talks over active voice.
    pet = app.primary_instance
    app.voice.release_media(reset_context=True)
    app.trigger_action("hello", from_single_click=False)
    serial_before = pet._timeline_serial
    pet._stop_action_audio()
    pet._music_replaced_action = "hello"
    app.dispatch_menu(MenuCommand("speak", "line"))
    assert app.voice.busy
    pet._reconcile_action_audio("hello")
    assert pet._timeline_serial == serial_before
    assert app.voice.busy and pet._sounding_action is None

    # 7. Showcase mode blocks activation greeting autoplay.
    app.voice.release_media(reset_context=True)
    app._playback.resume_base(app)
    app._playback._showcase.append((app._current_form(), []))
    assert not app._speak(trigger="greeting", autoplay=True)
    app._playback._showcase.clear()


def test_instant_form_action_interrupts_speech_without_starting_a_form_change_line(tmp_path, create_app):
    pet = _multiform_definition(tmp_path)
    audio = tmp_path / "fox.wav"
    audio.write_bytes(wav_bytes())
    speaking = VoiceClipDefinition("greet", audio, "你好", "greeting", 1000, triggers=("greeting",))
    changed = replace(speaking, id="change", triggers=("form_change",), forms=("whiteFox",))
    pet = replace(
        pet, voice_pack=VoicePackDefinition(tmp_path / "voice.json", (speaking, changed), cooldown_ms=0),
        actions=tuple(replace(action, audio_path=audio) if action.key == "foxResident" else action
                      for action in pet.actions),
    )
    app, player, _ = create_app(_StaticPetRegistry(pet), pet_id=pet.pet_id, form_switch_mode="instant")
    app.dispatch_menu(MenuCommand("speak", "greet"))
    finished = player.play.call_args.kwargs["on_finished"]
    app.trigger_action("foxResident", target_form="whiteFox")
    assert app._current_form() == "whiteFox" and app.timeline.action == "foxResident"
    assert not app.voice.busy and app._sounding_action == "foxResident"
    finished(7, True)
    assert player.play.call_count == 1
    app._audio_player.play.assert_called_once()


def test_busy_voice_reschedules_wander_and_releasing_voice_does_not_dispatch_it(tmp_path, create_app):
    voice_fixture(tmp_path)
    app, player, _ = create_app(PetRegistry(tmp_path, None), wander_enabled=True)
    app.dispatch_menu(MenuCommand("speak", "line"))
    app.begin_wander()
    assert app.voice.busy and app.wander_target is None and app.wander_timer.isActive()
    player.play.call_args.kwargs["on_finished"](7, True)
    assert not app.voice.busy and app.wander_target is None and app.timeline.action == "rest"

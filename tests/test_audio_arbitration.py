"""Verify process-wide speech and SFX ownership without audio hardware."""

import json
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock
from zlib import crc32

import pytest
from PySide6.QtCore import QObject, QUrl
from PySide6.QtMultimedia import QMediaPlayer

from app_support import FakeHook, FakeStartup, FakeTray, MemorySettingsStore, _StaticPetRegistry
from multiform_app_support import _multiform_definition
from shiyi_desktop_pet.app import DesktopPetApplication
from shiyi_desktop_pet.audio_arbitration import SfxArbitrator, SpeechPriority, SpeechRequest, VoiceArbitrator
from shiyi_desktop_pet.audio_player import ActionAudioPlayer
from shiyi_desktop_pet.multiform import RuntimeCommand, RuntimeCommandKind
from shiyi_desktop_pet.menu_controller import MenuCommand
from shiyi_desktop_pet.music_controller import MusicController
from shiyi_desktop_pet.music_pack import FormMusicDefinition, MusicPackDefinition, MusicTrackDefinition, UserMusicLibrary
from shiyi_desktop_pet.resource_locator import resource_root
from shiyi_desktop_pet.pet_registry import PetRegistry
from shiyi_desktop_pet.settings import AppSettings
from shiyi_desktop_pet.voice_controller import VoiceController
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoicePackDefinition
from shiyi_desktop_pet.voice_player import VoicePlayer
from test_music_repertoire import _FakeAudioOutput, _FakeMediaPlayer, _attach_music_pack
from test_voice_integration import create_app, voice_fixture


@pytest.fixture
def speech_pair(qapp, tmp_path):
    def create(*, stagger_ms=0, intent_ttl_ms=8000, silence_gap_ms=2000):
        owner = QObject()
        now = [100]
        generations = {"alpha": 0, "beta": 0}
        player = Mock(spec=VoicePlayer, reports_playback_start=True)
        player.play.return_value = 1
        arb = VoiceArbitrator(
            owner, player=player, now_ms=lambda: now[0],
            is_current=lambda instance_id, generation: generations.get(instance_id) == generation,
            stagger_ms=stagger_ms, intent_ttl_ms=intent_ttl_ms, silence_gap_ms=silence_gap_ms,
        )

        def endpoint(instance_id):
            return VoiceController(
                owner, arbitrator=arb, instance_id=instance_id, generation=lambda: generations[instance_id],
                bubble=Mock(), start_speaking=Mock(), stop_speaking=Mock(), now_ms=lambda: now[0],
            )

        alpha, beta = endpoint("alpha"), endpoint("beta")
        clip = VoiceClipDefinition("greeting", tmp_path / "voice_greeting.wav", "Hello", "greeting", 1000)
        pack = VoicePackDefinition(tmp_path / "voice.json", (clip,), cooldown_ms=3000)
        return SimpleNamespace(
            owner=owner, now=now, generations=generations, player=player, arb=arb,
            alpha=alpha, beta=beta, pack=pack,
        )

    return create


def test_only_verified_explicit_speech_can_preempt_and_stale_callbacks_do_nothing(speech_pair):
    f = speech_pair()
    assert f.alpha.speak(f.pack, form_id="idle", autoplay=True, form_speaking_action="speak")
    grant = f.arb.active_grant
    assert grant.instance_id == "alpha" and grant.priority is SpeechPriority.AUTOMATIC
    first = f.player.play.call_args.kwargs
    first["on_started"](1)
    assert f.alpha.speech_visual_state(f.alpha.utterance_id, f.now[0])[0]

    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    assert not f.beta.speak(f.pack, form_id="idle", clip_id="unknown")
    assert not f.beta.speak(f.pack, form_id="idle", is_valid=lambda: False)
    f.beta.release_media()
    f.player.release_media.assert_not_called()
    assert f.arb.active_grant == grant and f.alpha.busy and not f.beta.busy

    assert f.beta.speak(f.pack, form_id="idle", trigger="click")
    current = f.arb.active_grant
    assert current.instance_id == "beta" and current.priority is SpeechPriority.EXPLICIT
    f.alpha._bubble.dismiss.assert_called_once_with(fade=False)
    f.player.release_media.assert_called_once()
    assert not f.alpha.busy and f.beta.busy and f.arb.active_audio
    first["on_started"](1)
    first["on_finished"](1, True)
    assert not f.arb.release(grant)
    f.alpha.close()
    assert f.arb.active_grant == current and f.beta.busy
    f.player.play.call_args.kwargs["on_finished"](1, True)
    assert not f.beta.busy and not f.arb.active_audio


def test_unavailable_manual_audio_cannot_preempt_without_subtitles(speech_pair):
    f = speech_pair()
    assert f.alpha.speak(f.pack, form_id="idle")
    current = f.arb.active_grant
    f.beta.configure(AppSettings(voice_subtitles_enabled=False))
    f.player.can_play.return_value = False
    assert not f.beta.speak(f.pack, form_id="idle")
    assert f.arb.active_grant == current and f.alpha.busy
    f.player.release_media.assert_not_called()


def test_text_and_audio_share_one_grant_and_late_ai_replies_are_dropped(speech_pair):
    f = speech_pair()
    assert f.alpha.speak(f.pack, form_id="idle", autoplay=True)
    before = f.arb.active_grant
    replaced = f.beta.begin_ai_request()
    cancelled = f.beta.begin_ai_request()
    assert not f.beta.complete_ai_reply(replaced, "Old", duration_ms=500)
    assert not f.alpha.complete_ai_reply(cancelled, "Wrong instance", duration_ms=500)
    assert f.beta.cancel_ai_request(cancelled)
    assert not f.beta.complete_ai_reply(cancelled, "Cancelled", duration_ms=500)
    stale = f.beta.begin_ai_request()
    f.generations["beta"] += 1
    assert not f.beta.complete_ai_reply(stale, "Stale generation", duration_ms=500)
    assert f.arb.active_grant == before and f.alpha.busy

    current = f.beta.begin_ai_request()
    assert not f.beta.complete_ai_reply(current, "  ", duration_ms=500)
    assert f.beta.complete_ai_reply(current, "Current", duration_ms=500)
    assert not f.beta.complete_ai_reply(current, "Repeated", duration_ms=500)
    assert f.arb.active_grant.kind == "text" and f.arb.active_grant.generation == 1
    assert f.beta.busy and not f.alpha.busy and not f.arb.active_audio
    assert f.beta.speech_visual_state(f.beta.utterance_id, f.now[0]) == (False, 0)
    f.beta._start_speaking.assert_not_called()
    f.beta._bubble.show_text.assert_called_once_with("Current")
    f.player.play.assert_called_once()
    next_pack = replace(f.pack, cooldown_ms=0)
    assert f.alpha.speak(next_pack, form_id="idle")
    assert not f.beta.busy and f.arb.active_audio


def test_staggered_automatic_intents_obey_silence_instance_cooldown_and_round_robin(speech_pair):
    stagger_ms = 1500
    f = speech_pair(stagger_ms=stagger_ms)
    delay = {key: crc32(key.encode()) % (stagger_ms + 1) for key in ("alpha", "beta")}
    first, second = sorted(delay, key=delay.get)
    assert delay[first] and delay[first] < delay[second]
    assert not f.alpha.speak(f.pack, form_id="idle", autoplay=True)
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    assert not f.arb.dispatch_pending()
    f.now[0] += delay[first]
    assert f.arb.dispatch_pending().instance_id == first
    f.now[0] += 100
    f.player.play.call_args.kwargs["on_finished"](1, True)
    done = f.now[0]
    assert not getattr(f, first).speak(f.pack, form_id="idle", autoplay=True)
    f.now[0] = done + 1999
    assert not f.arb.dispatch_pending()
    f.now[0] = done + 2000
    assert f.arb.dispatch_pending().instance_id == second

    f = speech_pair()
    assert f.alpha.speak(replace(f.pack, cooldown_ms=0), form_id="idle", autoplay=True)
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    f.player.play.call_args.kwargs["on_finished"](1, True)
    assert not f.alpha.speak(f.pack, form_id="idle", autoplay=True)
    f.now[0] += 2000
    assert f.arb.dispatch_pending().instance_id == "beta"
    f.player.play.call_args.kwargs["on_finished"](1, True)
    f.now[0] += 2000
    assert f.arb.dispatch_pending().instance_id == "alpha"


def test_automatic_intent_expires_without_refresh_and_is_revalidated_at_dispatch(speech_pair):
    f = speech_pair(intent_ttl_ms=2500)
    assert f.alpha.speak(f.pack, form_id="idle")
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    f.now[0] += 1000
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    f.player.play.call_args.kwargs["on_finished"](1, True)
    f.now[0] += 2000
    assert not f.arb.dispatch_pending()
    f.player.play.assert_called_once()

    f = speech_pair(stagger_ms=1500)
    valid = [True]
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True, is_valid=lambda: valid[0])
    valid[0] = False
    f.now[0] += 1500
    assert not f.arb.dispatch_pending()
    f.player.play.assert_not_called()


def test_qt_timer_dispatches_pending_speech_after_silence(speech_pair, qtbot):
    f = speech_pair(silence_gap_ms=20)
    assert f.alpha.speak(f.pack, form_id="idle")
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    f.player.play.call_args.kwargs["on_finished"](1, True)
    assert not f.beta.busy and f.arb.active_grant is None
    f.now[0] += 20
    qtbot.waitUntil(lambda: f.beta.busy)
    assert f.arb.active_grant.instance_id == "beta"


def test_recorded_audio_failure_keeps_subtitle_grant_for_remaining_duration(speech_pair, qtbot):
    f = speech_pair()
    assert f.alpha.speak(f.pack, form_id="idle")
    callbacks = f.player.play.call_args.kwargs
    callbacks["on_started"](1)
    f.now[0] += 950
    callbacks["on_finished"](1, False)
    assert f.alpha.busy and f.arb.active_audio
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    assert 0 < f.alpha._fallback_timer.remainingTime() <= 51
    qtbot.waitUntil(lambda: not f.alpha.busy)
    assert not f.arb.active_audio and f.arb.active_grant is None


@pytest.mark.parametrize("fault", ["player-release", "revoke-callback", "new-playback"])
def test_v25_voice_grant_exception_retires_only_the_failed_operation(speech_pair, fault):
    f = speech_pair()
    activity = []
    f.arb.activityChanged.connect(lambda: activity.append(f.arb.active_audio))
    assert f.alpha.speak(f.pack, form_id="idle")
    if fault == "player-release":
        f.player.release_media.side_effect = OSError("injected voice cleanup fault")
    elif fault == "revoke-callback":
        f.alpha._bubble.dismiss.side_effect = OSError("injected voice cleanup fault")
    else:
        f.player.play.side_effect = OSError("injected voice cleanup fault")

    with pytest.raises(OSError, match="injected voice cleanup fault"):
        f.beta.speak(f.pack, form_id="idle")
    assert not f.alpha.busy and not f.beta.busy
    assert f.arb.active_grant is None and not f.arb.active_audio
    assert activity == [True, False]
    f.player.release_media.side_effect = None
    f.player.play.side_effect = None
    assert f.beta.speak(f.pack, form_id="idle")


def test_v25_release_failure_republishes_activity_and_schedules_pending(speech_pair):
    f = speech_pair()
    activity = []
    f.arb.activityChanged.connect(lambda: activity.append(f.arb.active_audio))
    assert f.alpha.speak(f.pack, form_id="idle")
    assert not f.beta.speak(f.pack, form_id="idle", autoplay=True)
    f.player.release_media.side_effect = OSError("injected voice cleanup fault")
    with pytest.raises(OSError, match="injected voice cleanup fault"):
        f.arb.release(f.arb.active_grant)
    assert activity == [True, False] and not f.alpha.busy
    assert f.arb.active_grant is None and f.arb._timer.isActive()
    f.player.release_media.side_effect = None
    f.now[0] += 2000
    assert f.arb.dispatch_pending().instance_id == "beta"


def test_v25_reentrant_revoke_preserves_new_grant_even_when_callback_raises(qapp):
    arbiter = VoiceArbitrator()
    start_new = Mock(return_value=True)
    start_superseded = Mock(return_value=True)
    newer = []

    def revoke(_old):
        grant = arbiter.request("new", SpeechRequest(0, "voice", SpeechPriority.EXPLICIT, lambda: start_new, Mock()))
        newer.append(grant)
        raise OSError("injected reentrant revoke fault")

    assert arbiter.request("old", SpeechRequest(0, "voice", SpeechPriority.EXPLICIT, lambda: lambda _: True, revoke))
    with pytest.raises(OSError, match="injected reentrant revoke fault"):
        arbiter.request("superseded", SpeechRequest(0, "voice", SpeechPriority.EXPLICIT, lambda: start_superseded, Mock()))
    assert len(newer) == 1 and newer[0] is arbiter.active_grant
    assert arbiter.active_grant.instance_id == "new" and arbiter.active_audio
    start_new.assert_called_once_with(newer[0])
    start_superseded.assert_not_called()


def test_voice_arbitration_repeated_grants_leave_no_stale_owner(qapp):
    arbiter = VoiceArbitrator()
    completed = []
    previous = None
    for index in range(500):
        current = arbiter.request(str(index % 3), SpeechRequest(
            0, "voice", SpeechPriority.EXPLICIT, lambda: lambda _: True, completed.append,
        ))
        assert current is not None and arbiter.owns(current)
        if previous is not None:
            assert not arbiter.release(previous)
        previous = current
    assert arbiter.release(previous)
    assert arbiter.active_grant is None and not arbiter.active_audio
    assert len(completed) == 500 and len(set(completed)) == 500


@pytest.mark.parametrize("failure", ["envelope", "player"])
@pytest.mark.parametrize("subtitles", [False, True])
def test_v06_voice_resume_failure_finishes_the_suspended_grant(speech_pair, monkeypatch, failure, subtitles):
    f = speech_pair()
    f.alpha.voice_subtitles_enabled = subtitles
    # Only a mouth animation requests an envelope on resume.
    speaking_action = "speak" if failure == "envelope" else None
    assert f.alpha.speak(f.pack, form_id="idle", form_speaking_action=speaking_action)
    original = f.arb.active_grant
    f.player.play.call_args.kwargs["on_started"](1)
    f.now[0] += 750
    f.alpha.release_pack_media(f.pack.manifest_path.parent, lambda _: True)
    assert f.alpha._utterance.suspended

    def fail(*args, **kwargs):
        raise OSError("injected voice resume failure")

    if failure == "envelope":
        f.alpha._utterance.envelope_job = None
        monkeypatch.setattr("shiyi_desktop_pet.voice_controller.request_speech_envelope", fail)
    else:
        f.player.play.side_effect = fail
    f.alpha.resume_pack_media(lambda _: False)
    if subtitles:
        assert f.arb.owns(original) and f.alpha.busy and not f.arb.media_busy(original)
        assert 0 < f.alpha._fallback_timer.remainingTime() <= 251
        f.alpha._fallback_timer.timeout.emit()
    assert not f.alpha.busy and f.arb.active_grant is None and not f.arb.active_audio


def test_v06_failed_voice_resume_preserves_the_reentrant_grant(speech_pair):
    f = speech_pair()
    assert f.alpha.speak(f.pack, form_id="idle")
    f.alpha.release_pack_media(f.pack.manifest_path.parent, lambda _: True)
    original = f.arb.active_grant

    def fail_after_preemption(*args, **kwargs):
        f.player.play.side_effect = None
        assert f.beta.speak(f.pack, form_id="idle")
        raise OSError("old playback failed after preemption")

    f.player.play.side_effect = fail_after_preemption
    f.alpha.resume_pack_media(lambda _: False)
    assert not f.alpha.busy and f.beta.busy
    assert not f.arb.owns(original) and f.arb.owns(f.beta._utterance.grant)
    assert f.arb.media_busy(f.beta._utterance.grant)


class _Sound:
    def __init__(self, *, accepted=True):
        self.callback = None
        self.playing = False
        self.accepted = accepted
        self.plays = 0

    def set_finished_callback(self, callback):
        self.callback = callback

    def play(self, path, *, volume, loop):
        self.plays += 1
        self.playing = self.accepted
        return self.accepted

    def stop(self):
        if self.playing:
            self.playing = False
            self.callback()


def test_sfx_slots_coalesce_automatic_and_only_manual_can_preempt(qapp):
    arb = SfxArbitrator()
    alpha, beta, gamma = (_Sound() for _ in range(3))
    stopped = []

    def play(who, sound, *, manual=False, generation=0, name="clip.wav", loop=False):
        return arb.play_sfx(
            who, generation, sound, Path(name), volume=0.8, loop=loop,
            on_finished=lambda: stopped.append(who), manual=manual,
        )

    a = play("alpha", alpha, loop=True)
    old = alpha.callback
    assert play("alpha", alpha, loop=True) == a and alpha.plays == 1
    b = play("beta", beta, manual=True)
    assert a.slot_id != b.slot_id and arb.has_active_sfx()
    assert play("gamma", gamma) is None and gamma.plays == 0
    c = play("gamma", gamma, manual=True)
    assert c.slot_id == a.slot_id and stopped == ["alpha"]
    assert not alpha.playing and beta.playing and gamma.playing
    assert old() is False and not arb.stop(a) and not arb.finish(a)
    assert arb.stop(b) and gamma.playing and arb.has_active_sfx()
    assert arb.stop(c) and not arb.has_active_sfx()
    assert stopped == ["alpha", "beta", "gamma"]


def test_sfx_generation_and_aggregate_ducking_survive_finish_order(speech_pair):
    f = speech_pair()
    arb = SfxArbitrator(is_current=lambda instance_id, generation: f.generations.get(instance_id) == generation)
    music = Mock()
    host = SimpleNamespace(voice_arbitrator=f.arb, sfx_arbitrator=arb, music=music)
    update = lambda: DesktopPetApplication._sync_music_ducking(host)
    f.arb.activityChanged.connect(update)
    arb.activityChanged.connect(update)
    alpha, beta = _Sound(), _Sound()
    observed = []

    def play(who, sound):
        return arb.play_sfx(
            who, f.generations[who], sound, Path("clip.wav"), volume=0.8, loop=False,
            on_finished=lambda: observed.append(who),
        )

    assert f.alpha.speak(f.pack, form_id="idle")
    a = play("alpha", alpha)
    b = play("beta", beta)
    stale = alpha.callback
    f.generations["alpha"] += 1
    replacement = play("alpha", alpha)
    assert replacement.generation == 1 and replacement.slot_id == a.slot_id
    f.player.play.call_args.kwargs["on_finished"](1, True)
    assert f.arb.active_audio  # A stale voice callback cannot alter the old grant.
    f.alpha.release_media()
    assert stale() is False and observed == []
    assert all(call.args == (True,) for call in music.set_ducked.call_args_list)
    assert arb.stop(b) and arb.has_active_sfx()
    music.set_ducked.assert_called_with(True)
    assert arb.stop(replacement) and not arb.has_active_sfx()
    music.set_ducked.assert_called_with(False)


def test_two_pet_host_keeps_other_pets_audio_on_idle_and_close(tmp_path, create_app, qtbot):
    directory = voice_fixture(tmp_path, talking=False)
    manifest_path = directory / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["actions"]["hello"]["audio"] = "audio_hello.wav"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "audio_hello.wav").write_bytes((directory / "voice_line.wav").read_bytes())
    app, voice_player, _ = create_app(PetRegistry(tmp_path, None), autonomous_actions_enabled=False)
    first = app.instance_router.primary_instance
    second = app.add_instance_for_testing("second", pet_id="speaker")
    second.animation_timer.stop()
    second._audio_player = Mock(spec=ActionAudioPlayer)
    third = app.add_instance_for_testing("third", pet_id="speaker")
    third.animation_timer.stop()
    third._audio_player = Mock(spec=ActionAudioPlayer)

    assert first._speak(clip_id="line")
    assert not second._speak(clip_id="missing") and first.voice.busy
    superseded = second.voice.begin_ai_request()
    assert second._speak(clip_id="line")
    assert not second.voice.complete_ai_reply(superseded, "Late", duration_ms=500)
    assert not first.voice.busy and second.voice.busy
    voice_finished = voice_player.play.call_args.kwargs["on_finished"]

    # Dedicated-audio actions on other pets must never interrupt second's active voice.
    first.trigger_action("hello")
    third.trigger_action("hello")
    qtbot.waitUntil(lambda: first.timeline.action == third.timeline.action == "hello")
    assert first._sfx_handle is not None and third._sfx_handle is not None and second.voice.busy and app.music._ducked
    survivor = third._sfx_handle
    first._on_timeline_action_started(first.catalog.idle_action_for(first._current_form()))
    assert first._sfx_handle is None and third._sfx_handle == survivor and second.voice.busy and app.music._ducked
    app._close_pet_instance(first.instance_id)
    assert second.voice.busy and third._sfx_handle == survivor and app.music._ducked

    voice_finished(7, True)
    assert not second.voice.busy and app.music._ducked
    third._audio_player.set_finished_callback.call_args.args[0]()
    assert third._sfx_handle is None and not app.music._ducked


def test_hide_cancels_only_that_pets_automatic_voice_and_pin_keeps_it(tmp_path, create_app, monkeypatch):
    voice_fixture(tmp_path, talking=False)
    app, player, _ = create_app(PetRegistry(tmp_path, None), autonomous_actions_enabled=False)
    now = [1000]
    monkeypatch.setattr(app, "_now_ms", lambda: now[0])
    first = app.primary_instance
    second = app.add_instance_for_testing("second", pet_id="speaker")
    third = app.add_instance_for_testing("third", pet_id="speaker")
    arb = app.voice_arbitrator

    assert first._speak(clip_id="line")
    grant = arb.active_grant
    assert not second._speak(trigger="greeting", autoplay=True)
    assert not third._speak(trigger="greeting", autoplay=True)
    assert set(arb._pending) == {second.instance_id, third.instance_id}
    hidden_request = arb._pending[second.instance_id].request

    second.always_on_top = not second.always_on_top
    second._apply_pin()
    assert second.window.isVisible() and second.instance_id in arb._pending
    player.release_media.assert_not_called()

    ai_request = second.voice.begin_ai_request()
    assert ai_request is not None
    second.window.hide()
    assert set(arb._pending) == {third.instance_id}
    assert hidden_request.prepare() is None
    assert not second._speak(trigger="greeting", autoplay=True)
    assert set(arb._pending) == {third.instance_id}
    assert arb.active_grant == grant
    assert arb._ai_requests[second.instance_id] == ai_request
    player.play.call_args.kwargs["on_finished"](7, True)
    second.window.show()
    now[0] += 3000
    assert arb.dispatch_pending().instance_id == third.instance_id
    assert player.play.call_count == 2
    assert not second.voice.busy and not second.voice._selector._history


def test_pinning_pet_keeps_the_current_explicit_action_audio(tmp_path, create_app):
    directory = voice_fixture(tmp_path, talking=False)
    manifest_path = directory / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["actions"]["hello"]["audio"] = "audio_hello.wav"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "audio_hello.wav").write_bytes((directory / "voice_line.wav").read_bytes())
    app, _, _ = create_app(PetRegistry(tmp_path, None), autonomous_actions_enabled=False)
    pet = app.primary_instance
    pet.behavior.trigger_manual("hello")
    pet.playback.start("hello", pet._now_ms(), manual=True)
    handle = pet._sfx_handle
    assert handle is not None
    pet._audio_player.play.assert_called_once()
    pet._audio_player.stop.reset_mock()

    pet.always_on_top = not pet.always_on_top
    pet._apply_pin()
    assert pet.window.isVisible() and pet._sfx_handle == handle
    pet._audio_player.stop.assert_not_called()
    pet._audio_player.play.assert_called_once()


@pytest.mark.parametrize("change", ["ended", "different", "restarted", "elapsed", "still_running"])
def test_queued_interaction_voice_requires_its_original_live_timeline(
    tmp_path, create_app, monkeypatch, change,
):
    voice_fixture(tmp_path, talking=False)
    app, player, _ = create_app(PetRegistry(tmp_path, None), autonomous_actions_enabled=False)
    now = [1000]
    monkeypatch.setattr(app, "_now_ms", lambda: now[0])
    first = app.primary_instance
    pet = app.add_instance_for_testing("second", pet_id="speaker")
    arb = app.voice_arbitrator
    monkeypatch.setattr(arb, "_stagger_ms", 0)
    monkeypatch.setattr(arb, "_silence_gap_ms", 0)
    select = Mock(wraps=pet.voice._selector.select)
    monkeypatch.setattr(pet.voice._selector, "select", select)

    assert first._speak(clip_id="line")
    pet.behavior.trigger_manual("hello")
    pet.timeline.start("hello", now[0])
    assert not pet._speak(trigger="interaction", action="hello", autoplay=True)
    assert pet.instance_id in arb._pending
    if change == "ended":
        pet.behavior.manual_finished()
    elif change == "different":
        pet.behavior.trigger_manual("manualShowcase")
        pet.timeline.start("manualShowcase", now[0])
    elif change == "restarted":
        pet.timeline.start("hello", now[0])
    elif change == "elapsed":
        spec = pet.catalog.spec("hello")
        now[0] += spec.cycle_ms * spec.loops + spec.hold_ms
    player.play.call_args.kwargs["on_finished"](7, True)
    dispatched = arb.dispatch_pending()
    if change == "still_running":
        assert dispatched.instance_id == pet.instance_id
        assert player.play.call_count == 2
    else:
        assert dispatched is None
        player.play.assert_called_once()
        select.assert_not_called()
        assert not pet.voice._selector._history and pet.voice._next_autoplay_ms == 0


def test_form_change_voice_rejects_old_event_and_accepts_new_resident_timeline(
    tmp_path, create_app, monkeypatch,
):
    definition = _multiform_definition(tmp_path)
    pack = VoicePackDefinition(tmp_path / "voice.json", (
        VoiceClipDefinition("manual", tmp_path / "manual.wav", "Manual", "general", 1000),
        VoiceClipDefinition("fox", tmp_path / "fox.wav", "Fox", "general", 1000,
                            forms=("whiteFox",), triggers=("form_change",)),
    ))
    definition = replace(definition, voice_pack=pack)
    app, player, _ = create_app(_StaticPetRegistry(definition), pet_id=definition.pet_id,
                                form_switch_mode="instant", autonomous_actions_enabled=False)
    now = [1000]
    monkeypatch.setattr(app, "_now_ms", lambda: now[0])
    first = app.primary_instance
    pet = app.add_instance_for_testing("second", pet_id=definition.pet_id)
    arb = app.voice_arbitrator
    monkeypatch.setattr(arb, "_stagger_ms", 0)
    monkeypatch.setattr(arb, "_silence_gap_ms", 0)

    assert first._speak(clip_id="manual")
    pet._request_form("whiteFox", "foxResident")
    assert pet.timeline.action == "foxResident"
    old_request = arb._pending[pet.instance_id].request
    pet._request_form("human")
    pet._request_form("whiteFox", "foxResident")
    assert pet.timeline.action == "foxResident" and pet.stable_form_id == "whiteFox"
    assert arb._pending[pet.instance_id].request is not old_request
    assert old_request.prepare() is None
    assert not pet.voice._selector._history and pet.voice._next_autoplay_ms == 0

    player.play.call_args.kwargs["on_finished"](7, True)
    assert arb.dispatch_pending().instance_id == pet.instance_id
    assert player.play.call_count == 2 and player.play.call_args.args[0] == tmp_path / "fox.wav"


@pytest.mark.parametrize(("origin", "manual"), [
    ("manual", True), ("scripted", True), ("autoplay", False), ("preview", False),
])
def test_deferred_action_keeps_music_and_sfx_priority(tmp_path, create_app, monkeypatch, origin, manual):
    directory = voice_fixture(tmp_path, talking=False)
    manifest_path = directory / "pet.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["actions"]["hello"].update(audio="audio_hello.wav", autoplayWeight=1)
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
    (directory / "audio_hello.wav").write_bytes((directory / "voice_line.wav").read_bytes())
    app, _, _ = create_app(PetRegistry(tmp_path, None), autonomous_actions_enabled=False)
    pet = app.primary_instance
    pending = []
    music_request = Mock()
    sound_request = Mock(return_value=None)
    monkeypatch.setattr(pet, "_start_when_ready", lambda _action, _owner, start, **_: pending.append(start))
    monkeypatch.setattr(app.music, "ensure_playing_for_action", music_request)
    monkeypatch.setattr(app.sfx_arbitrator, "play_sfx", sound_request)

    if origin == "scripted":
        command = RuntimeCommand(RuntimeCommandKind.PLAY, action="hello", started_manual=True)
        pet._playback.execute_runtime_command(pet, command)
    elif origin == "preview":
        pet._playback.play_action(pet, "hello", defer_autonomous=True, manual=True, preview=True)
    else:
        pet.trigger_action("hello", manual=manual)
    music_request.assert_not_called()
    sound_request.assert_not_called()
    assert len(pending) == 1
    pending.pop()()
    assert music_request.call_args.kwargs["explicit"] is manual
    assert sound_request.call_args.kwargs["manual"] is manual

    if origin == "scripted":
        command = RuntimeCommand(RuntimeCommandKind.PLAY, action="hello")
        pet._playback.execute_runtime_command(pet, command, finished_action="hello")
        assert len(pending) == 1
        pending.pop()()
        assert music_request.call_args.kwargs["explicit"] is True
        assert sound_request.call_args.kwargs["manual"] is True


def test_action_player_ignores_old_media_callbacks_after_replacement(qapp, tmp_path, monkeypatch):
    backend = Mock(spec=QMediaPlayer)
    media_status = QMediaPlayer.MediaStatus
    media_error = QMediaPlayer.Error.ResourceError
    backend.mediaStatus.return_value = media_status.LoadedMedia
    backend.error.return_value = media_error
    backend.setSource.side_effect = lambda source: setattr(backend.source, "return_value", source)
    sound = ActionAudioPlayer()
    monkeypatch.setattr(sound, "_ensure_media_player", lambda: (backend, Mock()))
    monkeypatch.setattr(sound, "_has_backend", lambda: True)
    old = tmp_path / "old.mp3"
    new = tmp_path / "new.mp3"
    old.touch()
    new.touch()
    old_finished, new_finished = Mock(), Mock()
    sound.set_finished_callback(old_finished)
    assert sound.play(old)
    old_status_callback = backend.mediaStatusChanged.connect.call_args.args[0]
    old_error_callback = backend.errorOccurred.connect.call_args.args[0]

    sound.set_finished_callback(new_finished)
    assert sound.play(new)
    old_finished.assert_called_once()
    assert backend.source() == QUrl.fromLocalFile(str(new))
    backend.mediaStatus.return_value = media_status.EndOfMedia
    old_status_callback(media_status.EndOfMedia)
    old_error_callback(media_error, "late error")
    new_finished.assert_not_called()
    backend.mediaStatusChanged.connect.call_args.args[0](media_status.EndOfMedia)
    new_finished.assert_called_once()


@pytest.mark.parametrize("sidecar", [False, True])
def test_two_songyu_music_owners_reject_nonowner_and_stale_events(tmp_path, qapp, sidecar):
    track = MusicTrackDefinition("builtin", "配乐", tmp_path / "score.ogg")
    player = _FakeMediaPlayer()
    controller = MusicController(
        UserMusicLibrary(tmp_path / "music"), builtin_tracks=(track,),
        backend_factory=lambda _owner: (player, _FakeAudioOutput()),
    )
    pack = None
    if sidecar:
        config = FormMusicDefinition(
            "guzheng", "抚琴曲库", (replace(track, id="local"),), trigger_actions=("guzhengPlay",),
        )
        pack = MusicPackDefinition(tmp_path / "music.json", {config.form_key: config})
    controller.configure(sound_enabled=True, form_music_mode="music_library")
    controller.set_form_track_continue_predicate(lambda _owner: False, owner_aware=True)
    controller.sync_context("songyu", "default", pack, instance_id="main")
    controller.sync_context("songyu", "guzheng", pack, instance_id="second", generation=2)
    controller.sync_context("songyu", "guzheng", pack, instance_id="main")
    first = controller.owner
    assert first is not None and first.instance_id == "second"
    assert controller.holds_form("second", 2) and not controller.holds_form("main")
    assert not controller.replaces_action_audio("guzhengPlay", instance_id="main")
    assert not controller.ensure_playing_for_action("guzhengPlay", instance_id="main")
    assert not controller.toggle_paused(instance_id="main")
    assert not controller.play_track(track.id, instance_id="main")
    assert not controller.toggle_paused(instance_id="second", generation=1)
    controller.release_pack_media(instance_id="main")
    assert controller.owner == first and player.playing

    old_callback, = player._callbacks
    assert controller.ensure_playing_for_action("guzhengPlay", instance_id="main", explicit=True)
    second = controller.owner
    assert second is not None and second.instance_id == "main"
    assert controller.replaces_action_audio("guzhengPlay", instance_id="main")
    assert not controller.ensure_playing_for_action("guzhengPlay", instance_id="second", generation=2, explicit=True)
    controller.release_instance("second", generation=2)

    finished = []
    controller.formTrackFinished.connect(lambda owner, token: finished.append((owner, token)))
    old_callback(QMediaPlayer.MediaStatus.EndOfMedia)
    old_callback(QMediaPlayer.MediaStatus.InvalidMedia)
    assert controller.owner == second and player.playing and finished == []
    completion, = player._callbacks
    completion(QMediaPlayer.MediaStatus.EndOfMedia)
    completion(QMediaPlayer.MediaStatus.EndOfMedia)
    assert finished == [(second, second.track_token)]
    assert controller.is_finished_track(second, second.track_token)
    assert not controller.playing and not controller.holds_form("main")

    controller.sync_context("songyu", "guzheng", pack, instance_id="main", generation=1)
    assert controller.holds_form("main", 1)
    assert controller.play_track(track.id)
    manual = controller.owner
    assert manual is not None and manual.kind == "manual" and manual.instance_id is None
    controller.sync_context("songyu", "guzheng", pack, instance_id="second", generation=3)
    assert not controller.ensure_playing_for_action("guzhengPlay", instance_id="second", generation=3, explicit=True)
    controller.sync_context("songyu", "default", pack, instance_id="main", generation=1)
    completion(QMediaPlayer.MediaStatus.EndOfMedia)
    assert controller.owner == manual and controller.current_track == track and player.playing
    assert not controller.is_finished_track(second, second.track_token)
    controller.release_media()


def test_songyu_form_music_holds_only_after_backend_start_and_releases_on_error(tmp_path, qapp):
    player = _FakeMediaPlayer()
    player.mediaStatus = lambda: QMediaPlayer.MediaStatus.LoadingMedia
    output = _FakeAudioOutput()
    controller = MusicController(
        UserMusicLibrary(tmp_path / "music"),
        builtin_tracks=(MusicTrackDefinition("score", "配乐", tmp_path / "score.ogg"),),
        backend_factory=lambda _owner: None,
    )
    controller.configure(sound_enabled=True, form_music_mode="music_library")
    controller.sync_context("songyu", "guzheng", None)
    assert controller.owner is None
    assert not controller.replaces_action_audio("guzhengPlay")

    controller._backend_factory = lambda _owner: (player, output)
    assert not controller.ensure_playing_for_action("guzhengPlay")
    assert controller.owner is not None and not controller.holds_form("main")
    callback, = player._callbacks
    callback(QMediaPlayer.MediaStatus.LoadedMedia)
    assert controller.holds_form("main") and controller.replaces_action_audio("guzhengPlay")
    callback(QMediaPlayer.MediaStatus.InvalidMedia)
    assert controller.owner is None and not controller.replaces_action_audio("guzhengPlay")

    assert not controller.ensure_playing_for_action("guzhengPlay")
    controller._start_timer.timeout.emit()
    assert controller.owner is None and not controller.holds_form("main")


@pytest.mark.parametrize("sidecar", [False, True])
def test_two_songyu_windows_finish_only_the_music_owner_and_continue_in_locked_form(tmp_path, qapp, sidecar):
    if sidecar:
        definition = _attach_music_pack(tmp_path, replace(_multiform_definition(tmp_path), pet_id="songyu"))
        form = "whiteFox"
    else:
        definition = PetRegistry(resource_root() / "pets", None).refresh().by_id("songyu")
        assert definition is not None and definition.music_pack is None
        form = "guzheng"
    player = _FakeMediaPlayer()
    store = MemorySettingsStore(
        replace(
            AppSettings(), pet_id=definition.pet_id, gaze_enabled=False, form_switch_mode="instant",
            form_music_mode="music_library", autonomous_actions_enabled=False,
        )
    )
    app = DesktopPetApplication(
        qapp, settings_store=store, startup_manager=FakeStartup(), pet_registry=_StaticPetRegistry(definition),
        hook_factory=FakeHook, tray_factory=FakeTray, voice_player=Mock(spec=VoicePlayer),
        audio_player=Mock(spec=ActionAudioPlayer), auto_check_updates=False,
    )
    app.music._library = UserMusicLibrary(tmp_path / "music")
    app.music._backend_factory = lambda _owner: (player, _FakeAudioOutput())
    try:
        app.start(startup=True)
        main = app.primary_instance
        secondary = app.add_instance_for_testing("secondary", pet_id="songyu")
        main.animation_timer.stop()
        secondary.animation_timer.stop()
        for pet in (secondary, main):
            app.dispatch_menu(MenuCommand("form", form, instance_id=pet.instance_id))
        assert secondary.holding_form_for_song and not main.holding_form_for_song

        app._settings = replace(app.settings, auto_form_switch_enabled=False)
        first = app.music.owner
        ended, = player._callbacks
        ended(QMediaPlayer.MediaStatus.EndOfMedia)
        assert app.music.owner is not None and app.music.owner.track_token > first.track_token
        assert secondary.holding_form_for_song and secondary._current_form() == form
        assert not secondary.multiform.exit_requested
        renewed, = player._callbacks
        ended(QMediaPlayer.MediaStatus.EndOfMedia)
        assert renewed in player._callbacks

        app._settings = replace(app.settings, auto_form_switch_enabled=True)
        renewed(QMediaPlayer.MediaStatus.EndOfMedia)
        assert secondary.multiform.exit_requested or secondary._current_form() == definition.default_form
        assert not main.multiform.exit_requested and main._current_form() == form
    finally:
        app.shutdown()


@pytest.mark.parametrize("transition", ["pause", "manual-track", "other-owner", "backend-error"])
def test_form_music_reconciles_current_dedicated_action_audio(tmp_path, qapp, qtbot, transition):
    definition = _attach_music_pack(tmp_path, replace(_multiform_definition(tmp_path), pet_id="songyu"))
    action = "foxResident"
    form = "whiteFox"
    action_audio = tmp_path / "performance.wav"
    action_audio.touch()
    config = replace(definition.music_pack.for_form(form), trigger_actions=(action,))
    definition = replace(
        definition,
        music_pack=replace(definition.music_pack, forms={form: config}),
        actions=tuple(replace(item, audio_path=action_audio) if item.action_id == action else item
                      for item in definition.actions),
    )
    player = _FakeMediaPlayer()
    player.mediaStatus = lambda: QMediaPlayer.MediaStatus.LoadingMedia
    first_audio = Mock(spec=ActionAudioPlayer)
    second_audio = Mock(spec=ActionAudioPlayer)
    first_audio.play.return_value = second_audio.play.return_value = True
    app = DesktopPetApplication(
        qapp, settings_store=MemorySettingsStore(replace(
            AppSettings(), pet_id=definition.pet_id, form_switch_mode="instant",
            form_music_mode="music_library", autonomous_actions_enabled=False,
        )),
        startup_manager=FakeStartup(), pet_registry=_StaticPetRegistry(definition),
        hook_factory=FakeHook, tray_factory=FakeTray, voice_player=Mock(spec=VoicePlayer),
        audio_player=first_audio, auto_check_updates=False,
    )
    app.music._library = UserMusicLibrary(tmp_path / "music")
    app.music._backend_factory = lambda _owner: (player, _FakeAudioOutput())
    manual_track = MusicTrackDefinition("manual", "Manual", tmp_path / "manual.ogg")
    app.music.set_builtin_tracks((manual_track,))
    try:
        app.start(startup=True)
        first = app.primary_instance
        second = app.add_instance_for_testing("second", pet_id="songyu")
        second._audio_player = second_audio
        for pet in (first, second):
            pet.animation_timer.stop()
            app.dispatch_menu(MenuCommand("form", form, instance_id=pet.instance_id))

        first.trigger_action(action, manual=False)
        qtbot.waitUntil(lambda: first.timeline.action == action)
        assert first._sounding_action == action and not app.music.playing
        first_audio.play.assert_called_once()
        original, = player._callbacks
        original(QMediaPlayer.MediaStatus.LoadedMedia)
        assert first.holding_form_for_song and first._sfx_handle is None
        assert first._sounding_action is None and first._music_replaced_action == action
        assert second._music_replaced_action is None

        # A different pet's quick controls cannot pause the owner of a form track.
        assert not app.ui.state_for(second.instance_id).has_music
        app.dispatch_menu(MenuCommand("music_toggle", instance_id=second.instance_id))
        assert first.holding_form_for_song and not app.music.paused

        if transition == "pause":
            app.dispatch_menu(MenuCommand("music_toggle", instance_id=first.instance_id))
            assert app.music.paused
        elif transition == "manual-track":
            app.dispatch_menu(MenuCommand("music_select", manual_track.id))
            assert app.music.owner.kind == "manual" and app.music.current_track == manual_track
        elif transition == "other-owner":
            second.trigger_action(action, manual=True)
            qtbot.waitUntil(lambda: second.timeline.action == action)
            assert app.music.owner.instance_id == second.instance_id
            assert second._sounding_action == action
        else:
            original(QMediaPlayer.MediaStatus.InvalidMedia)
            assert app.music.owner is None

        assert not first.holding_form_for_song
        assert first._sounding_action == action and first._music_replaced_action is None
        assert first._sfx_handle is not None and first_audio.play.call_count == 2
        original(QMediaPlayer.MediaStatus.InvalidMedia)
        assert first_audio.play.call_count == 2

        if transition == "pause":
            app.dispatch_menu(MenuCommand("music_toggle", instance_id=first.instance_id))
            assert first.holding_form_for_song and first._sfx_handle is None
        elif transition == "other-owner":
            current, = player._callbacks
            current(QMediaPlayer.MediaStatus.LoadedMedia)
            assert second.holding_form_for_song and second._sfx_handle is None
            assert first._sfx_handle is not None and first_audio.play.call_count == 2
        else:
            second_audio.play.assert_not_called()
    finally:
        app.shutdown()

"""Exercise the voice pack's speaking clock without an audio device."""

import wave

import pytest
from PySide6.QtCore import QObject, QUrl, Signal
from PySide6.QtMultimedia import QSoundEffect

from shiyi_desktop_pet import voice_player as voice_module
from shiyi_desktop_pet.voice_controller import VoiceController
from shiyi_desktop_pet.voice_pack import VoiceClipDefinition, VoicePackDefinition
from shiyi_desktop_pet.voice_player import VoicePlayer


class _LoadingSoundEffect(QObject):
    Status = QSoundEffect.Status
    statusChanged = Signal()
    playingChanged = Signal()

    def __init__(self, parent):
        super().__init__(parent)
        self._source = QUrl()
        self.state = self.Status.Null
        self.playing = False

    def source(self):
        return self._source

    def setSource(self, source):
        self._source = source
        self.state = self.Status.Null if source.isEmpty() else self.Status.Loading
        self.statusChanged.emit()

    def status(self):
        return self.state

    def isPlaying(self):
        return self.playing

    def setVolume(self, volume):
        pass

    def setLoopCount(self, count):
        pass

    def play(self):
        self.playing = True
        self.playingChanged.emit()

    def stop(self):
        self.playing = False
        self.playingChanged.emit()


@pytest.fixture
def voice_pack(tmp_path):
    source = tmp_path / "voice_line.wav"
    with wave.open(str(source), "wb") as audio:
        audio.setparams((1, 2, 8_000, 0, "NONE", "not compressed"))
        audio.writeframes(b"\x00\x30" * 4_000)
    clip = VoiceClipDefinition(
        "line", source, "Hello", "greeting", 500, speaking_action="talk",
    )
    return VoicePackDefinition(tmp_path / "voice.json", (clip,))


@pytest.fixture
def wav_player(monkeypatch):
    monkeypatch.setattr(voice_module, "QSoundEffect", _LoadingSoundEffect)
    monkeypatch.setattr(voice_module, "_audio_available", lambda: True)
    return VoicePlayer()


def test_lip_sync_clock_waits_for_cold_wav_playback(qapp, voice_pack, wav_player):
    now = [100]
    started, stopped = [], []
    controller = VoiceController(
        player=wav_player, now_ms=lambda: now[0],
        start_speaking=lambda action, token: started.append((action, token)),
        stop_speaking=stopped.append,
    )
    try:
        assert controller.speak(voice_pack, form_id="default")
        token = controller.utterance_id
        effect, = wav_player.findChildren(_LoadingSoundEffect)
        assert effect.isPlaying() and effect.status() == effect.Status.Loading

        now[0] = 800
        assert controller.speech_visual_state(token, now[0]) == (False, 0)
        assert started == []
        effect.state = effect.Status.Ready
        effect.statusChanged.emit()
        assert started == [("talk", token)]
        assert controller.speech_visual_state(token, now[0]) == (True, 0)

        now[0] += 125
        effect.playingChanged.emit()
        assert controller.speech_visual_state(token, now[0]) == (True, 125)
        assert started == [("talk", token)]
        effect.stop()
        assert stopped == [token] and not controller.busy
    finally:
        controller.release_media()


def test_pending_voice_visual_is_retired_before_playback(qapp, voice_pack, wav_player):
    started = []
    controller = VoiceController(
        player=wav_player, start_speaking=lambda *args: started.append(args),
    )
    try:
        assert controller.speak(voice_pack, form_id="default")
        controller.retire_visual()
        effect, = wav_player.findChildren(_LoadingSoundEffect)
        effect.state = effect.Status.Ready
        effect.statusChanged.emit()
        assert controller.busy and started == []
    finally:
        controller.release_media()


def test_voice_stub_without_start_callback_uses_request_clock(qapp, voice_pack):
    class SilentStub:
        def play(self, path, *, volume, duration_ms, on_finished):
            return 1

        def release_media(self):
            pass

    now = [100]
    started = []
    controller = VoiceController(
        player=SilentStub(), now_ms=lambda: now[0],
        start_speaking=lambda action, token: started.append((action, token)),
    )
    try:
        assert controller.speak(voice_pack, form_id="default")
        token = controller.utterance_id
        assert started == [("talk", token)]
        now[0] += 125
        assert controller.speech_visual_state(token, now[0]) == (True, 125)
    finally:
        controller.release_media()

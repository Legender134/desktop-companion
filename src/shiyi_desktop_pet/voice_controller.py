"""Select voice lines and coordinate audio, subtitles and speaking visuals."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
from time import monotonic_ns
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer, Qt

from .voice_envelope import SpeechEnvelope, request_speech_envelope
from .voice_pack import VoiceClipDefinition, VoiceClipSelector, VoicePackDefinition
from .voice_player import VoicePlayer

if TYPE_CHECKING:
    from .settings import AppSettings
    from .speech_bubble import SpeechBubbleWindow


@dataclass(slots=True)
class _Utterance:
    id: int
    clip: VoiceClipDefinition
    requested_ms: int
    gain: float
    envelope_job: Future[SpeechEnvelope] | None
    envelope: SpeechEnvelope = SpeechEnvelope.make_continuous()
    started_ms: int | None = None
    visual_started: bool = False


class VoiceController(QObject):
    """Maintain one utterance independently of the action sound channel."""

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        player: VoicePlayer | None = None,
        bubble: SpeechBubbleWindow | None = None,
        bubble_factory: Callable[[], SpeechBubbleWindow] | None = None,
        start_speaking: Callable[[str, int], bool | None] | None = None,
        stop_speaking: Callable[[int], None] | None = None,
        on_busy_changed: Callable[[bool], None] | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        super().__init__(parent)
        self._player = player if player is not None else VoicePlayer(self)
        self._bubble = bubble
        self._bubble_factory = bubble_factory
        self._start_speaking = start_speaking
        self._stop_speaking = stop_speaking
        self._on_busy_changed = on_busy_changed
        self._now_ms = now_ms if now_ms is not None else lambda: monotonic_ns() // 1_000_000
        self._speech_timer = QTimer(self)
        self._speech_timer.setSingleShot(True)
        self._speech_timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._speech_timer.timeout.connect(self._sync_speech_visual)
        self._speaking_action: str | None = None
        self._selector = VoiceClipSelector()
        self._utterance: _Utterance | None = None
        self._utterance_id = 0
        self._next_autoplay_ms = 0
        self._fallback_timer: QTimer | None = None
        self._fallback_slot: Callable[[], None] | None = None
        self.voice_enabled = True
        self.voice_volume = 0.85
        self.voice_subtitles_enabled = True
        self.voice_autoplay_enabled = True
        self._theme = "system"

    @property
    def busy(self) -> bool:
        return self._utterance is not None

    @property
    def utterance_id(self) -> int:
        return self._utterance_id

    def configure(self, settings: AppSettings) -> None:
        subtitles_changed = self.voice_subtitles_enabled != settings.voice_subtitles_enabled
        self.voice_enabled = settings.voice_enabled
        self.voice_volume = max(0.0, min(1.0, settings.voice_volume))
        self.voice_subtitles_enabled = settings.voice_subtitles_enabled
        self.voice_autoplay_enabled = settings.voice_autoplay_enabled
        if self._theme != settings.ui_theme:
            self._theme = settings.ui_theme
            if self._bubble is not None:
                self._bubble.set_theme(self._theme)

        utterance = self._utterance
        if utterance is None:
            if not self.voice_subtitles_enabled and self._bubble is not None:
                self._bubble.dismiss()
            return
        if self._player.busy:
            if self.voice_enabled:
                self._player.set_volume(self.voice_volume * utterance.gain)
            else:
                self._player.release_media()
                if self.voice_subtitles_enabled:
                    self._arm_fallback(utterance)
        if not self.voice_subtitles_enabled:
            if self._bubble is not None:
                self._bubble.dismiss()
            if not self._player.busy:
                self._complete(utterance.id)
        elif subtitles_changed:
            self._show_subtitle(utterance.clip.text)

    def speak(
        self,
        pack: VoicePackDefinition | None,
        *,
        form_id: str,
        action_id: str | None = None,
        form_speaking_action: str | None = None,
        clip_id: str | None = None,
        category: str | None = None,
        trigger: str | None = None,
        autoplay: bool = False,
        allow_speaking_action: bool = True,
    ) -> bool:
        """Request a line. Automatic requests leave busy or cooling voice alone."""
        if pack is None or not (self.voice_enabled or self.voice_subtitles_enabled):
            return False
        now = self._now_ms()
        if autoplay and (not self.voice_autoplay_enabled or self.busy or now < self._next_autoplay_ms):
            return False
        clip = self._selector.select(
            pack, form_id=form_id, action_id=action_id, clip_id=clip_id,
            category=category, trigger=trigger,
        )
        if clip is None:
            return False
        self.release_media()
        self._utterance_id += 1
        utterance = _Utterance(
            self._utterance_id, clip, now, pack.volume * clip.volume, request_speech_envelope(clip.file),
        )
        self._utterance = utterance
        if self._on_busy_changed is not None:
            self._on_busy_changed(True)

        audio_id = None
        if self.voice_enabled:
            # Older injected players can still implement only the completion callback.
            start_callback = {}
            if getattr(self._player, "reports_playback_start", False) is True:
                start_callback["on_started"] = lambda _audio_id: self._audio_started(utterance.id)
            else:
                utterance.started_ms = utterance.requested_ms
            audio_id = self._player.play(
                clip.file,
                volume=self.voice_volume * utterance.gain,
                duration_ms=clip.duration_ms,
                on_finished=lambda _audio_id, success: self._audio_finished(utterance.id, success),
                **start_callback,
            )
        if self._utterance is not utterance:
            return False
        if audio_id is None:
            if not self.voice_subtitles_enabled:
                self.release_media()
                return False
            self._arm_fallback(utterance)
        if self.voice_subtitles_enabled:
            self._show_subtitle(clip.text)

        self._speaking_action = (
            pack.resolve_speaking_action(clip, form_id, form_speaking_action)
            if allow_speaking_action
            else None
        )
        self._sync_speech_visual()
        self._next_autoplay_ms = now + pack.cooldown_ms
        return True

    def speech_visual_state(self, token: int, now_ms: int) -> tuple[bool, int]:
        """Return (mouth_active, active_speech_ms) for the active speaking utterance."""
        utterance = self._utterance
        if utterance is None or utterance.id != token or utterance.started_ms is None:
            return False, 0
        elapsed = max(0, now_ms - utterance.started_ms)
        clip = utterance.clip
        end = clip.speech_end_ms if clip.speech_end_ms is not None else clip.duration_ms
        if elapsed < clip.speech_start_ms or elapsed >= end:
            return False, 0
        if utterance.envelope_job is not None and utterance.envelope_job.done():
            job, utterance.envelope_job = utterance.envelope_job, None
            if not job.cancelled() and job.exception() is None:
                utterance.envelope = job.result()
        return utterance.envelope.sample(elapsed, speech_start_ms=clip.speech_start_ms)

    def retire_visual(self) -> None:
        """Yield speaking visuals to an explicit action while letting audio and subtitles finish."""
        utterance = self._utterance
        self._speech_timer.stop()
        self._speaking_action = None
        if utterance is not None and utterance.visual_started:
            utterance.visual_started = False
            if self._stop_speaking is not None:
                self._stop_speaking(utterance.id)

    def _sync_speech_visual(self) -> None:
        utterance = self._utterance
        if utterance is None or utterance.started_ms is None or self._speaking_action is None:
            return
        clip = utterance.clip
        elapsed = self._now_ms() - utterance.started_ms
        end = clip.speech_end_ms if clip.speech_end_ms is not None else clip.duration_ms
        if elapsed < clip.speech_start_ms:
            self._speech_timer.start(clip.speech_start_ms - elapsed)
        elif elapsed < end:
            if not utterance.visual_started and self._start_speaking is not None:
                started = self._start_speaking(self._speaking_action, utterance.id)
                if started is False:
                    self._speaking_action = None
                    return
                utterance.visual_started = True
            self._speech_timer.start(max(1, end - elapsed))
        elif utterance.visual_started and self._stop_speaking is not None:
            utterance.visual_started = False
            self._stop_speaking(utterance.id)

    def continue_in_form(self, token: int, form_id: str) -> bool:
        """Keep eligible audio and subtitles while retiring the preceding form's animation."""
        utterance = self._utterance
        if utterance is None or utterance.id != token:
            return False
        if utterance.clip.forms and form_id not in utterance.clip.forms:
            return False
        self._speech_timer.stop()
        self._speaking_action = None
        if utterance.visual_started and self._stop_speaking is not None:
            self._stop_speaking(token)
            utterance.visual_started = False
        return True

    def release_media(self, *, reset_context: bool = False) -> None:
        """Interrupt immediately. A committed context change can reset selection."""
        self._player.release_media()
        self._clear_utterance(fade=False)
        if reset_context:
            self._selector = VoiceClipSelector()
            self._next_autoplay_ms = 0

    def _show_subtitle(self, text: str) -> None:
        if self._bubble is None and self._bubble_factory is not None:
            self._bubble = self._bubble_factory()
            self._bubble.set_theme(self._theme)
        if self._bubble is not None:
            self._bubble.show_text(text)

    def _arm_fallback(self, utterance: _Utterance) -> None:
        self._cancel_fallback()
        if utterance.started_ms is None:
            utterance.started_ms = utterance.requested_ms
        elapsed_ms = max(0, self._now_ms() - utterance.started_ms)
        if self._fallback_timer is None:
            self._fallback_timer = QTimer(self)
            self._fallback_timer.setSingleShot(True)
            self._fallback_timer.setTimerType(Qt.TimerType.PreciseTimer)
        token = utterance.id

        def finish() -> None:
            self._complete(token)

        self._fallback_slot = finish
        self._fallback_timer.timeout.connect(finish)
        self._fallback_timer.start(max(0, utterance.clip.duration_ms - elapsed_ms))
        self._sync_speech_visual()

    def _cancel_fallback(self) -> None:
        if self._fallback_timer is not None and self._fallback_slot is not None:
            self._fallback_timer.stop()
            self._fallback_timer.timeout.disconnect(self._fallback_slot)
            self._fallback_slot = None

    def _audio_started(self, token: int) -> None:
        utterance = self._utterance
        if utterance is None or utterance.id != token or utterance.started_ms is not None:
            return
        utterance.started_ms = self._now_ms()
        self._sync_speech_visual()

    def _audio_finished(self, token: int, success: bool) -> None:
        utterance = self._utterance
        if utterance is None or utterance.id != token:
            return
        if not success and self.voice_subtitles_enabled:
            self._arm_fallback(utterance)
        else:
            self._complete(token)

    def _complete(self, token: int) -> None:
        if self._utterance is not None and self._utterance.id == token:
            self._clear_utterance(fade=True)

    def _clear_utterance(self, *, fade: bool) -> None:
        self._speech_timer.stop()
        self._speaking_action = None
        utterance, self._utterance = self._utterance, None
        if utterance is not None and utterance.envelope_job is not None:
            utterance.envelope_job.cancel()
        self._cancel_fallback()
        if self._bubble is not None:
            self._bubble.dismiss(fade=fade)
        if utterance is not None and utterance.visual_started and self._stop_speaking is not None:
            self._stop_speaking(utterance.id)
        if utterance is not None and self._on_busy_changed is not None:
            self._on_busy_changed(False)

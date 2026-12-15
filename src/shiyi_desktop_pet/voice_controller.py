"""Select voice lines and coordinate audio, subtitles and speaking visuals."""

from __future__ import annotations

from collections.abc import Callable
from concurrent.futures import Future
from dataclasses import dataclass
import logging
from pathlib import Path
from time import monotonic_ns
from typing import TYPE_CHECKING

from PySide6.QtCore import QObject, QTimer, Qt

from .audio_arbitration import AiSpeechRequest, SpeechGrant, SpeechPriority, SpeechRequest, VoiceArbitrator
from .audio_player import path_in_pack
from .voice_envelope import SpeechEnvelope, request_speech_envelope
from .voice_pack import VoiceClipDefinition, VoiceClipSelector, VoicePackDefinition
from .voice_player import VoicePlayer

if TYPE_CHECKING:
    from .settings import AppSettings
    from .speech_bubble import SpeechBubbleWindow


_LOGGER = logging.getLogger(__name__)


@dataclass(slots=True)
class _Utterance:
    id: int
    clip: VoiceClipDefinition | None
    text: str
    duration_ms: int
    requested_ms: int
    gain: float
    envelope_job: Future[SpeechEnvelope] | None
    grant: SpeechGrant | None = None
    envelope: SpeechEnvelope = SpeechEnvelope.make_continuous()
    started_ms: int | None = None
    visual_started: bool = False
    media_attempt: int = 0
    suspended: bool = False


class VoiceController(QObject):
    """Maintain one utterance independently of the action sound channel."""

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        player: VoicePlayer | None = None,
        arbitrator: VoiceArbitrator | None = None,
        instance_id: str = "main",
        generation: Callable[[], int] | None = None,
        bubble: SpeechBubbleWindow | None = None,
        bubble_factory: Callable[[], SpeechBubbleWindow] | None = None,
        start_speaking: Callable[[str, int], bool | None] | None = None,
        stop_speaking: Callable[[int], None] | None = None,
        on_busy_changed: Callable[[bool], None] | None = None,
        now_ms: Callable[[], int] | None = None,
    ) -> None:
        super().__init__(parent)
        self._arbitrator = arbitrator
        self._instance_id = instance_id
        self._generation = generation if generation is not None else lambda: 0
        self._registration = arbitrator.register_instance(instance_id, self) if arbitrator is not None else None
        # An injected endpoint backend still plays through the shared arbiter.
        self._player = player
        if arbitrator is None and player is None:
            self._player = VoicePlayer(self)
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
        self._path_blocked: Callable[[Path], bool] | None = None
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
        if not self.voice_autoplay_enabled:
            self.cancel_automatic()
        if self._theme != settings.ui_theme:
            self._theme = settings.ui_theme
            if self._bubble is not None:
                self._bubble.set_theme(self._theme)

        utterance = self._utterance
        if utterance is None:
            if not self.voice_subtitles_enabled and self._bubble is not None:
                self._bubble.dismiss()
            return
        if self._media_busy(utterance):
            if self.voice_enabled:
                self._set_volume(utterance, self.voice_volume * utterance.gain)
            else:
                self._stop_media(utterance)
                if self.voice_subtitles_enabled:
                    self._arm_fallback(utterance)
        if not self.voice_subtitles_enabled:
            if self._bubble is not None:
                self._bubble.dismiss()
            if not self._media_busy(utterance):
                self._complete(utterance.id)
        elif subtitles_changed:
            self._show_subtitle(utterance.text)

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
        triggers: tuple[str, ...] = (),
        autoplay: bool = False,
        allow_speaking_action: bool = True,
        is_valid: Callable[[], bool] | None = None,
    ) -> bool:
        """Request a line. Automatic requests leave busy or cooling voice alone."""
        if pack is None or not (self.voice_enabled or self.voice_subtitles_enabled):
            return False
        if self._arbitrator is not None and not self._is_registered():
            return False
        if autoplay and (not self._can_autoplay() or (is_valid is not None and not is_valid())):
            return False
        generation = self._generation()

        def prepare() -> Callable[[SpeechGrant | None], bool] | None:
            if generation != self._generation() or (is_valid is not None and not is_valid()):
                return None
            if autoplay and not self._can_autoplay():
                return None
            if not (self.voice_enabled or self.voice_subtitles_enabled):
                return None
            clip = self._selector.select(
                pack, form_id=form_id, action_id=action_id, clip_id=clip_id,
                category=category, trigger=trigger, triggers=triggers,
            )
            if clip is None or (self._path_blocked is not None and self._path_blocked(clip.file)):
                return None
            if (
                self._arbitrator is not None and not self.voice_subtitles_enabled
                and not self._arbitrator.can_play(clip.file, player=self._player)
            ):
                return None
            speaking_action = (
                pack.resolve_speaking_action(clip, form_id, form_speaking_action)
                if allow_speaking_action else None
            )
            return lambda grant: self._start_clip(clip, pack, speaking_action, grant)

        if self._arbitrator is not None:
            grant = self._arbitrator.request(self._instance_id, SpeechRequest(
                generation, "voice",
                SpeechPriority.AUTOMATIC if autoplay else SpeechPriority.EXPLICIT,
                prepare, self._grant_revoked,
            ))
            return grant is not None and self._utterance is not None and self._utterance.grant == grant
        start = prepare()
        return start(None) if start is not None else False

    def _can_autoplay(self) -> bool:
        return self.voice_autoplay_enabled and not self.busy and self._now_ms() >= self._next_autoplay_ms

    def cancel_automatic(self) -> None:
        """Drop this endpoint's queued automatic requests."""
        if self._is_registered():
            self._arbitrator.cancel_automatic(self._instance_id)

    def _start_clip(
        self,
        clip: VoiceClipDefinition,
        pack: VoicePackDefinition,
        speaking_action: str | None,
        grant: SpeechGrant | None,
    ) -> bool:
        if grant is None:
            self.release_media()
        now = self._now_ms()
        self._utterance_id += 1
        utterance = _Utterance(
            self._utterance_id, clip, clip.text, clip.duration_ms, now, pack.volume * clip.volume,
            request_speech_envelope(clip.file) if speaking_action is not None else None, grant,
        )
        self._speaking_action = speaking_action
        self._utterance = utterance
        if self._on_busy_changed is not None:
            self._on_busy_changed(True)
        if self._utterance is not utterance:
            return False

        audio_id = self._play_clip(utterance)
        if self._utterance is not utterance:
            return False
        if audio_id is None:
            if not self.voice_subtitles_enabled:
                self._clear_utterance(fade=False)
                return False
            self._arm_fallback(utterance)
        if self.voice_subtitles_enabled:
            self._show_subtitle(clip.text)

        self._sync_speech_visual()
        self._next_autoplay_ms = now + pack.cooldown_ms
        return True

    def _play_clip(self, utterance: _Utterance) -> int | None:
        if not self.voice_enabled or utterance.clip is None:
            return None
        utterance.media_attempt += 1
        attempt = utterance.media_attempt
        playback = self._player if self._player is not None else self._arbitrator
        start_callback = {}
        if getattr(playback, "reports_playback_start", False) is True:
            start_callback["on_started"] = lambda _audio_id: self._audio_started(utterance.id, attempt)
        else:
            utterance.started_ms = self._now_ms()
        audio_args = dict(
            volume=self.voice_volume * utterance.gain, duration_ms=utterance.duration_ms,
            on_finished=lambda _audio_id, success: self._audio_finished(utterance.id, success, attempt),
            **start_callback,
        )
        path, grant = utterance.clip.file, utterance.grant
        return (
            self._arbitrator.play_voice(grant, path, player=self._player, **audio_args)
            if grant is not None else self._player.play(path, **audio_args)
        )

    def begin_ai_request(self) -> AiSpeechRequest | None:
        if not self._is_registered():
            return None
        return self._arbitrator.begin_ai_request(self._instance_id, self._generation())

    def cancel_ai_request(self, request: AiSpeechRequest) -> bool:
        if not self._is_registered() or request.instance_id != self._instance_id:
            return False
        return self._arbitrator.cancel_ai_request(request)

    def complete_ai_reply(self, request: AiSpeechRequest, text: str, *, duration_ms: int) -> bool:
        text = text.strip()
        if (
            not self._is_registered() or not text or duration_ms <= 0
            or request.instance_id != self._instance_id or request.generation != self._generation()
            or not self.voice_subtitles_enabled or not self._arbitrator.claim_ai_reply(request)
        ):
            return False

        def start(grant: SpeechGrant) -> bool:
            self._utterance_id += 1
            utterance = _Utterance(self._utterance_id, None, text, duration_ms, self._now_ms(), 0.0, None, grant)
            self._utterance = utterance
            self._show_subtitle(text)
            self._arm_fallback(utterance)
            if self._on_busy_changed is not None:
                self._on_busy_changed(True)
            return True

        return self._arbitrator.request(self._instance_id, SpeechRequest(
            request.generation, "text", SpeechPriority.EXPLICIT, lambda: start, self._grant_revoked,
        )) is not None

    def begin_ai_stream(self) -> SpeechGrant | None:
        """Reserve a bubble for an explicit chat while its response streams."""
        if not self._is_registered() or not self.voice_subtitles_enabled:
            return None

        def prepare() -> Callable[[SpeechGrant], bool] | None:
            bubble = self._ensure_bubble()
            if bubble is None:
                return None

            def start(grant: SpeechGrant) -> bool:
                self._utterance_id += 1
                self._utterance = _Utterance(
                    self._utterance_id, None, "", 0, self._now_ms(), 0.0, None, grant,
                )
                bubble.begin_stream()
                if self._on_busy_changed is not None:
                    self._on_busy_changed(True)
                return True

            return start

        return self._arbitrator.request(self._instance_id, SpeechRequest(
            self._generation(), "text", SpeechPriority.USER_CHAT, prepare, self._grant_revoked,
        ))

    def update_ai_stream(self, grant: SpeechGrant, text: str) -> None:
        if self.owns_ai_stream(grant):
            self._bubble.update_stream(text)

    def end_ai_stream(self, grant: SpeechGrant, text: str, *, duration_ms: int) -> None:
        if self.owns_ai_stream(grant):
            self._bubble.end_stream(text)
            utterance = self._utterance
            utterance.started_ms = self._now_ms()
            utterance.duration_ms = duration_ms
            self._arm_fallback(utterance)

    def cancel_ai_stream(self, grant: SpeechGrant) -> None:
        if grant.priority is SpeechPriority.USER_CHAT and self._utterance is not None:
            if self._utterance.grant == grant:
                self._clear_utterance(fade=False)

    def owns_ai_stream(self, grant: SpeechGrant) -> bool:
        utterance = self._utterance
        return (
            grant.priority is SpeechPriority.USER_CHAT and utterance is not None
            and utterance.grant == grant and self._owns_utterance(utterance)
        )

    def speech_visual_state(self, token: int, now_ms: int) -> tuple[bool, int]:
        """Return (mouth_active, active_speech_ms) for the active speaking utterance."""
        utterance = self._utterance
        if (
            utterance is None or utterance.id != token or utterance.started_ms is None
            or utterance.clip is None or utterance.suspended or not self._owns_utterance(utterance)
        ):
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
        if (
            utterance is None or utterance.started_ms is None
            or self._speaking_action is None or utterance.clip is None or utterance.suspended
            or not self._owns_utterance(utterance)
        ):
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
        if utterance is None or utterance.id != token or utterance.clip is None or not self._owns_utterance(utterance):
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
        attached = self._is_registered()
        if attached:
            self._arbitrator.cancel_pending(self._instance_id)
        elif self._arbitrator is None and self._player is not None:
            self._player.release_media()
        self._clear_utterance(fade=False)
        if reset_context:
            self._selector = VoiceClipSelector()
            self._next_autoplay_ms = 0
            if attached:
                self._arbitrator.reset_single_instance_silence(self._instance_id)

    def release_pack_media(self, directory: Path, path_blocked: Callable[[Path], bool]) -> None:
        self._path_blocked = path_blocked
        utterance = self._utterance
        if (
            utterance is not None and utterance.clip is not None and self._media_busy(utterance)
            and path_in_pack(utterance.clip.file, directory)
        ):
            utterance.suspended = True
            utterance.media_attempt += 1
            self._speech_timer.stop()
            self._cancel_fallback()
            self._stop_media(utterance, strict=True)
        if issubclass(type(self._player), VoicePlayer):
            self._player.release_pending_pack_media(directory)
        if self._arbitrator is not None:
            self._arbitrator.release_pending_pack_media(directory)

    def resume_pack_media(self, path_blocked: Callable[[Path], bool]) -> None:
        utterance = self._utterance
        if (
            utterance is None or utterance.clip is None or not utterance.suspended
            or not self._owns_utterance(utterance) or path_blocked(utterance.clip.file)
        ):
            return

        def is_current() -> bool:
            return self._utterance is utterance and not utterance.suspended and self._owns_utterance(utterance)

        previous_timing = utterance.started_ms, utterance.requested_ms
        utterance.suspended = False
        utterance.started_ms = None
        utterance.requested_ms = self._now_ms()
        try:
            if self._speaking_action is not None and (
                utterance.envelope_job is None or utterance.envelope_job.cancelled()
            ):
                utterance.envelope_job = request_speech_envelope(utterance.clip.file)
            if not is_current():
                return
            audio_id = self._play_clip(utterance)
        except Exception:
            _LOGGER.exception("Could not resume voice after pack change")
            if not is_current():
                return
            utterance.media_attempt += 1
            try:
                if self._media_busy(utterance):
                    self._stop_media(utterance)
            except Exception:
                _LOGGER.exception("Could not stop failed voice resume")
            audio_id = None
        if not is_current():
            return
        if audio_id is None:
            if self.voice_subtitles_enabled:
                utterance.started_ms, utterance.requested_ms = previous_timing
                self._arm_fallback(utterance)
            else:
                self._clear_utterance(fade=False)
        else:
            self._sync_speech_visual()

    def retire_pack_media(self, directory: Path) -> None:
        utterance = self._utterance
        if (
            utterance is not None and utterance.suspended and utterance.clip is not None
            and path_in_pack(utterance.clip.file, directory)
        ):
            self._clear_utterance(fade=False)

    def close(self) -> None:
        self.release_media()
        if self._arbitrator is not None and self._registration is not None:
            self._arbitrator.unregister_instance(self._instance_id, self._registration)
            self._registration = None

    def _grant_revoked(self, grant: SpeechGrant) -> None:
        if self._utterance is not None and self._utterance.grant == grant:
            self._clear_utterance(fade=False)

    def _is_registered(self) -> bool:
        return self._arbitrator is not None and self._arbitrator.is_registered(self._instance_id, self._registration)

    def _owns_utterance(self, utterance: _Utterance) -> bool:
        grant = utterance.grant
        return grant is None or (grant.generation == self._generation() and self._arbitrator.owns(grant))

    def _media_busy(self, utterance: _Utterance) -> bool:
        if utterance.grant is not None:
            return self._arbitrator.media_busy(utterance.grant)
        return bool(self._player.busy)

    def _set_volume(self, utterance: _Utterance, volume: float) -> None:
        if utterance.grant is not None:
            self._arbitrator.set_volume(utterance.grant, volume)
        else:
            self._player.set_volume(volume)

    def _stop_media(self, utterance: _Utterance, *, strict: bool = False) -> None:
        if utterance.grant is not None:
            self._arbitrator.stop_media(utterance.grant, strict=strict)
        elif strict and issubclass(type(self._player), VoicePlayer):
            self._player.release_media(strict=True)
        else:
            self._player.release_media()

    def _ensure_bubble(self) -> SpeechBubbleWindow | None:
        if self._bubble is None and self._bubble_factory is not None:
            self._bubble = self._bubble_factory()
            self._bubble.set_theme(self._theme)
        return self._bubble

    def _show_subtitle(self, text: str) -> None:
        bubble = self._ensure_bubble()
        if bubble is not None:
            bubble.show_text(text)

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
            if self._fallback_slot is finish:
                self._complete(token)

        self._fallback_slot = finish
        self._fallback_timer.timeout.connect(finish)
        self._fallback_timer.start(min(2**31 - 1, max(0, utterance.duration_ms - elapsed_ms)))
        self._sync_speech_visual()

    def _cancel_fallback(self) -> None:
        if self._fallback_timer is not None and self._fallback_slot is not None:
            self._fallback_timer.stop()
            self._fallback_timer.timeout.disconnect(self._fallback_slot)
            self._fallback_slot = None

    def _audio_started(self, token: int, attempt: int) -> None:
        utterance = self._utterance
        if (
            utterance is None or utterance.id != token or utterance.media_attempt != attempt
            or utterance.suspended or utterance.started_ms is not None
            or not self._owns_utterance(utterance)
        ):
            return
        utterance.started_ms = self._now_ms()
        self._sync_speech_visual()

    def _audio_finished(self, token: int, success: bool, attempt: int) -> None:
        utterance = self._utterance
        if (
            utterance is None or utterance.id != token or utterance.media_attempt != attempt
            or utterance.suspended or not self._owns_utterance(utterance)
        ):
            return
        if not success and self.voice_subtitles_enabled:
            self._arm_fallback(utterance)
        else:
            self._complete(token)

    def _complete(self, token: int) -> None:
        if self._utterance is not None and self._utterance.id == token and self._owns_utterance(self._utterance):
            self._clear_utterance(fade=True)

    def _clear_utterance(self, *, fade: bool) -> None:
        self._speech_timer.stop()
        self._speaking_action = None
        utterance, self._utterance = self._utterance, None
        if utterance is not None and utterance.grant is not None:
            self._arbitrator.release(utterance.grant, notify=False)
        if utterance is not None and utterance.envelope_job is not None:
            utterance.envelope_job.cancel()
        self._cancel_fallback()
        if self._bubble is not None:
            self._bubble.dismiss(fade=fade)
        if utterance is not None and utterance.visual_started and self._stop_speaking is not None:
            self._stop_speaking(utterance.id)
        if utterance is not None and self._on_busy_changed is not None:
            self._on_busy_changed(False)

"""Process-wide ownership for speech, action sounds, and music."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from enum import IntEnum
from itertools import count
from pathlib import Path
from time import monotonic_ns
from typing import Literal
from zlib import crc32

from PySide6.QtCore import QObject, QTimer, Qt, Signal
from shiboken6 import isValid

from .audio_player import ActionAudioPlayer, path_in_pack
from .voice_player import Completion, Started, VoicePlayer


@dataclass(frozen=True, slots=True)
class MusicOwner:
    kind: str
    instance_id: str | None
    generation: int | None
    form_id: str | None
    track_token: int


class SpeechPriority(IntEnum):
    AUTOMATIC = 0
    USER_CHAT = 1
    EXPLICIT = 2


SpeechKind = Literal["voice", "text"]


@dataclass(frozen=True, slots=True)
class SpeechGrant:
    instance_id: str
    generation: int
    grant_id: int
    kind: SpeechKind
    priority: SpeechPriority


@dataclass(frozen=True, slots=True)
class AiSpeechRequest:
    instance_id: str
    generation: int
    request_id: int


SpeechStart = Callable[[SpeechGrant], bool]


@dataclass(frozen=True, slots=True)
class SpeechRequest:
    generation: int
    kind: SpeechKind
    priority: SpeechPriority
    prepare: Callable[[], SpeechStart | None]
    on_revoked: Callable[[SpeechGrant], None]


@dataclass(slots=True)
class _Speech:
    grant: SpeechGrant
    on_revoked: Callable[[SpeechGrant], None]
    playback: _VoicePlayback | None = None


@dataclass(frozen=True, slots=True)
class _VoicePlayback:
    player: VoicePlayer


@dataclass(frozen=True, slots=True)
class _SpeechIntent:
    request: SpeechRequest
    ready_ms: int
    expires_ms: int


def _always_current(_instance_id: str, _generation: int) -> bool:
    return True


class VoiceArbitrator(QObject):
    """Serialize spoken lines and visible text on the GUI thread."""

    activityChanged = Signal()

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        player: VoicePlayer | None = None,
        is_current: Callable[[str, int], bool] = _always_current,
        now_ms: Callable[[], int] | None = None,
        silence_gap_ms: int = 2000,
        stagger_ms: int = 1500,
        intent_ttl_ms: int = 8000,
    ) -> None:
        super().__init__(parent)
        self._player = player if player is not None else VoicePlayer(self)
        self._is_current = is_current
        self._now_ms = now_ms if now_ms is not None else lambda: monotonic_ns() // 1_000_000
        self._silence_gap_ms = silence_gap_ms
        self._stagger_ms = stagger_ms
        self._intent_ttl_ms = intent_ttl_ms
        self._ids = count(1)
        self._endpoints: dict[str, object] = {}
        self._pending: dict[str, _SpeechIntent] = {}
        self._ai_requests: dict[str, AiSpeechRequest] = {}
        self._active: _Speech | None = None
        self._last_automatic: str | None = None
        self._next_automatic_ms = 0
        self._published_activity = False
        self._timer = QTimer(self)
        self._timer.setSingleShot(True)
        self._timer.setTimerType(Qt.TimerType.PreciseTimer)
        self._timer.timeout.connect(self.dispatch_pending)

    @property
    def active_grant(self) -> SpeechGrant | None:
        return self._active.grant if self._active is not None else None

    @property
    def active_audio(self) -> bool:
        # A recorded line retains its usual ducking in subtitle fallback.
        return self._active is not None and self._active.grant.kind == "voice"

    @property
    def reports_playback_start(self) -> bool:
        return getattr(self._player, "reports_playback_start", False) is True

    def register_instance(self, instance_id: str, endpoint: QObject) -> object:
        previous = self._endpoints.get(instance_id)
        if previous is not None:
            self.unregister_instance(instance_id, previous)
        identity = object()
        self._endpoints[instance_id] = identity

        def endpoint_destroyed() -> None:
            if isValid(self) and isValid(self._timer):
                self.unregister_instance(instance_id, identity, notify=False)

        endpoint.destroyed.connect(endpoint_destroyed)
        return identity

    def is_registered(self, instance_id: str, identity: object | None) -> bool:
        return identity is not None and self._endpoints.get(instance_id) is identity

    def unregister_instance(self, instance_id: str, identity: object, *, notify: bool = True) -> None:
        if self._endpoints.get(instance_id) is not identity:
            return
        self._endpoints.pop(instance_id)
        self.cancel_pending(instance_id)
        grant = self.active_grant
        if grant is not None and grant.instance_id == instance_id:
            self.release(grant, notify=notify)

    def cancel_pending(self, instance_id: str) -> None:
        self._ai_requests.pop(instance_id, None)
        self.cancel_automatic(instance_id)

    def cancel_automatic(self, instance_id: str) -> None:
        self._pending.pop(instance_id, None)
        self._schedule()

    def reset_single_instance_silence(self, instance_id: str) -> None:
        if self._endpoints.keys() == {instance_id} and self._active is None:
            self._next_automatic_ms = 0

    def begin_ai_request(self, instance_id: str, generation: int) -> AiSpeechRequest | None:
        if not self._is_current(instance_id, generation):
            return None
        request = AiSpeechRequest(instance_id, generation, next(self._ids))
        self._ai_requests[instance_id] = request
        return request

    def cancel_ai_request(self, request: AiSpeechRequest) -> bool:
        if self._ai_requests.get(request.instance_id) != request:
            return False
        del self._ai_requests[request.instance_id]
        return True

    def claim_ai_reply(self, request: AiSpeechRequest) -> bool:
        return self.cancel_ai_request(request) and self._is_current(request.instance_id, request.generation)

    def request(self, instance_id: str, request: SpeechRequest) -> SpeechGrant | None:
        if not self._is_current(instance_id, request.generation):
            return None
        if request.priority is not SpeechPriority.AUTOMATIC:
            return self._grant(instance_id, request)

        now = self._now_ms()
        current = self._pending.get(instance_id)
        if current is None or current.expires_ms <= now or current.request.generation != request.generation:
            delay = crc32(instance_id.encode()) % (self._stagger_ms + 1) if len(self._endpoints) > 1 else 0
            self._pending[instance_id] = _SpeechIntent(request, now + delay, now + self._intent_ttl_ms)
        else:
            self._pending[instance_id] = _SpeechIntent(request, current.ready_ms, current.expires_ms)
        grant = self.dispatch_pending()
        return grant if grant is not None and grant.instance_id == instance_id else None

    def dispatch_pending(self) -> SpeechGrant | None:
        now = self._now_ms()
        self._drop_stale_intents(now)
        if self._active is None and now >= self._next_automatic_ms:
            ready = sorted(instance_id for instance_id, intent in self._pending.items() if intent.ready_ms <= now)
            if self._last_automatic is not None:
                ready.sort(key=lambda instance_id: instance_id <= self._last_automatic)
            for instance_id in ready:
                intent = self._pending.pop(instance_id, None)
                if intent is None:
                    continue
                grant = self._grant(instance_id, intent.request)
                if grant is not None:
                    self._last_automatic = instance_id
                    return grant
                if self._active is not None or self._now_ms() < self._next_automatic_ms:
                    break
        self._schedule()
        return None

    def _drop_stale_intents(self, now: int) -> None:
        for instance_id, intent in tuple(self._pending.items()):
            if intent.expires_ms <= now or not self._is_current(instance_id, intent.request.generation):
                del self._pending[instance_id]

    def _schedule(self) -> None:
        self._timer.stop()
        if self._active is None and self._pending:
            now = self._now_ms()
            deadline = min(
                min(intent.expires_ms, max(intent.ready_ms, self._next_automatic_ms))
                for intent in self._pending.values()
            )
            self._timer.start(max(0, deadline - now))

    def _grant(self, instance_id: str, request: SpeechRequest) -> SpeechGrant | None:
        if not self._is_current(instance_id, request.generation):
            return None
        start = request.prepare()
        if start is None or not self._is_current(instance_id, request.generation):
            return None
        previous = self._active
        if previous is not None and (
            request.priority is SpeechPriority.AUTOMATIC or request.priority < previous.grant.priority
        ):
            return None
        if request.priority is not SpeechPriority.AUTOMATIC:
            self._ai_requests.pop(instance_id, None)
        self._pending.pop(instance_id, None)
        grant = SpeechGrant(instance_id, request.generation, next(self._ids), request.kind, request.priority)
        active = _Speech(grant, request.on_revoked)
        self._active = active
        self._timer.stop()
        try:
            if previous is not None:
                self._dispose_speech(previous, notify=True)
            if self._active is not active:
                return None
            if not self._is_current(instance_id, request.generation) or not start(grant):
                if self._active is active:
                    self._retire_speech(active, notify=True)
                return None
        except Exception as error:
            if self._active is active:
                try:
                    self._retire_speech(active, notify=True)
                except Exception as cleanup_error:
                    error.add_note(f"Voice grant cleanup failed: {cleanup_error}")
            raise
        finally:
            self._publish_activity()
            self._schedule()
        return grant if self._active is active else None

    def release(self, grant: SpeechGrant, *, notify: bool = True) -> bool:
        active = self._active
        if active is None or active.grant != grant:
            return False
        try:
            self._retire_speech(active, notify=notify)
        finally:
            self._publish_activity()
            self._schedule()
        return True

    def _retire_speech(self, active: _Speech, *, notify: bool) -> None:
        self._active = None
        self._next_automatic_ms = self._now_ms() + self._silence_gap_ms
        self._dispose_speech(active, notify=notify)

    @staticmethod
    def _dispose_speech(active: _Speech, *, notify: bool) -> None:
        playback, active.playback = active.playback, None
        try:
            if playback is not None:
                playback.player.release_media()
        except Exception as error:
            if notify:
                try:
                    active.on_revoked(active.grant)
                except Exception as revoke_error:
                    error.add_note(f"Voice revoke callback failed: {revoke_error}")
            raise
        if notify:
            active.on_revoked(active.grant)

    def _publish_activity(self) -> None:
        active = self.active_audio
        if self._published_activity != active:
            self._published_activity = active
            self.activityChanged.emit()

    def _owned(self, grant: SpeechGrant) -> _Speech | None:
        active = self._active
        if active is not None and active.grant == grant and self._is_current(grant.instance_id, grant.generation):
            return active
        return None

    def owns(self, grant: SpeechGrant) -> bool:
        return self._owned(grant) is not None

    def can_play(self, path: Path, *, player: VoicePlayer | None = None) -> bool:
        can_play = getattr(self._player if player is None else player, "can_play", None)
        return can_play(path) is not False if can_play is not None else path.is_file()

    def play_voice(
        self,
        grant: SpeechGrant,
        path: Path,
        *,
        volume: float,
        duration_ms: int,
        on_finished: Completion,
        on_started: Started | None = None,
        player: VoicePlayer | None = None,
    ) -> int | None:
        active = self._owned(grant)
        if active is None or grant.kind != "voice":
            return None
        playback = _VoicePlayback(self._player if player is None else player)
        active.playback = playback

        def current() -> bool:
            return active.playback is playback and self._owned(grant) is active

        def started(token: int) -> None:
            if current() and on_started is not None:
                on_started(token)

        def finished(token: int, success: bool) -> None:
            if current():
                active.playback = None
                on_finished(token, success)

        start_callback = {"on_started": started} if on_started is not None else {}
        token = playback.player.play(
            path, volume=volume, duration_ms=duration_ms, on_finished=finished, **start_callback,
        )
        if token is None and current():
            active.playback = None
        return token

    def media_busy(self, grant: SpeechGrant) -> bool:
        active = self._owned(grant)
        return active is not None and active.playback is not None

    def stop_media(self, grant: SpeechGrant, *, strict: bool = False) -> None:
        active = self._owned(grant)
        if active is not None and active.playback is not None:
            playback = active.playback
            active.playback = None
            # Injected players still implement the original no-argument interface.
            if strict and issubclass(type(playback.player), VoicePlayer):
                playback.player.release_media(strict=True)
            else:
                playback.player.release_media()

    def release_pending_pack_media(self, directory: Path) -> None:
        if issubclass(type(self._player), VoicePlayer):
            self._player.release_pending_pack_media(directory)

    def set_volume(self, grant: SpeechGrant, volume: float) -> None:
        active = self._owned(grant)
        if active is not None and active.playback is not None:
            set_volume = getattr(active.playback.player, "set_volume", None)
            if set_volume is not None:
                set_volume(volume)


@dataclass(frozen=True, slots=True)
class SfxHandle:
    instance_id: str
    generation: int
    slot_id: int
    token: int


@dataclass(slots=True)
class _Sfx:
    handle: SfxHandle
    player: ActionAudioPlayer
    path: Path
    volume: float
    loop: bool
    manual: bool
    on_finished: Callable[[], None]
    attempt: int = 0
    suspended: bool = False


class SfxArbitrator(QObject):
    """Limit simultaneous action sounds to two slots and one per instance."""

    activityChanged = Signal()

    def __init__(
        self, parent: QObject | None = None, *, is_current: Callable[[str, int], bool] = _always_current,
    ) -> None:
        super().__init__(parent)
        self._is_current = is_current
        self._ids = count(1)
        self._slots: list[_Sfx | None] = [None, None]
        self._published_activity = False

    def has_active_sfx(self) -> bool:
        return any(sfx is not None for sfx in self._slots)

    def play_sfx(
        self,
        instance_id: str,
        generation: int,
        player: ActionAudioPlayer,
        path: Path,
        *,
        volume: float,
        loop: bool,
        on_finished: Callable[[], None],
        manual: bool = False,
    ) -> SfxHandle | None:
        if not self._is_current(instance_id, generation) or any(
            sfx is not None and sfx.player is player and sfx.handle.instance_id != instance_id
            for sfx in self._slots
        ):
            return None
        own = next((sfx for sfx in self._slots if sfx is not None and sfx.handle.instance_id == instance_id), None)
        if own is not None and own.handle.generation == generation and not manual:
            if own.manual:
                return None
            if own.path == path and own.loop == loop:
                return own.handle
        slot = own.handle.slot_id if own is not None else next(
            (index for index, sfx in enumerate(self._slots) if sfx is None), None,
        )
        if slot is None and manual:
            interrupted = min(
                (sfx for sfx in self._slots if sfx is not None and not sfx.manual),
                key=lambda sfx: sfx.handle.token, default=None,
            )
            if interrupted is not None:
                can_play = getattr(player, "can_play", None)
                if can_play is not None and can_play(path) is False:
                    return None
                slot = interrupted.handle.slot_id
        if slot is None:
            return None

        previous = self._slots[slot]
        handle = SfxHandle(instance_id, generation, slot, next(self._ids))
        started = _Sfx(handle, player, path, volume, loop, manual, on_finished)
        self._slots[slot] = started
        try:
            if previous is not None:
                previous.player.stop()
                self._notify(previous)
            if self._slots[slot] is not started:
                return None
            if not self._is_current(instance_id, generation):
                self.finish(handle)
                return None
            self._start_playback(started)
        except Exception:
            self.stop(handle)
            raise
        self._publish_activity()
        return handle if self._slots[slot] is started else None

    def _start_playback(self, sfx: _Sfx) -> None:
        sfx.attempt += 1
        attempt = sfx.attempt

        def finished() -> bool:
            if sfx.attempt == attempt and not sfx.suspended:
                return self.finish(sfx.handle)
            return False

        sfx.player.set_finished_callback(finished)
        if sfx.player.play(sfx.path, volume=sfx.volume, loop=sfx.loop) is False:
            finished()

    def release_pack_media(
        self, player: ActionAudioPlayer, directory: Path, path_blocked: Callable[[Path], bool],
    ) -> None:
        sfx = next((entry for entry in self._slots if entry is not None and entry.player is player), None)
        affected = sfx is not None and path_in_pack(sfx.path, directory)
        if affected:
            sfx.suspended = True
            sfx.attempt += 1
        release = getattr(player, "release_pack_media", None)
        if release is not None:
            release(directory, path_blocked)
        elif affected:
            player.stop()

    def resume_pack_media(self, player: ActionAudioPlayer, path_blocked: Callable[[Path], bool]) -> None:
        for sfx in self._slots:
            if sfx is None or sfx.player is not player or not sfx.suspended or path_blocked(sfx.path):
                continue
            if not self._is_current(sfx.handle.instance_id, sfx.handle.generation):
                self.finish(sfx.handle)
                return
            sfx.suspended = False
            try:
                self._start_playback(sfx)
            except Exception:
                self.stop(sfx.handle)
                raise
            return

    def retire_pack_media(self, directory: Path) -> None:
        for sfx in tuple(self._slots):
            if sfx is not None and sfx.suspended and path_in_pack(sfx.path, directory):
                self.finish(sfx.handle)

    def stop(self, handle: SfxHandle) -> bool:
        return self._retire(handle, stop=True)

    def finish(self, handle: SfxHandle) -> bool:
        return self._retire(handle, stop=False)

    def _retire(self, handle: SfxHandle, *, stop: bool) -> bool:
        if not 0 <= handle.slot_id < len(self._slots):
            return False
        sfx = self._slots[handle.slot_id]
        if sfx is None or sfx.handle != handle:
            return False
        self._slots[handle.slot_id] = None
        try:
            if stop:
                sfx.player.stop()
            self._notify(sfx)
        finally:
            self._publish_activity()
        return True

    def _notify(self, sfx: _Sfx) -> None:
        if self._is_current(sfx.handle.instance_id, sfx.handle.generation):
            sfx.on_finished()

    def _publish_activity(self) -> None:
        active = self.has_active_sfx()
        if self._published_activity != active:
            self._published_activity = active
            self.activityChanged.emit()

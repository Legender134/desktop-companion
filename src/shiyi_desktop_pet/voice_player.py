"""On-demand Qt audio playback for the independent voice channel."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, QUrl

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer, QSoundEffect
except (ImportError, OSError):  # pragma: no cover - Qt multimedia may be unavailable
    QAudioOutput = QMediaDevices = QMediaPlayer = QSoundEffect = None

from .audio_player import _stop_and_clear_source, _wav_source, path_in_pack


_LOGGER = logging.getLogger(__name__)
_PLAYBACK_GRACE_MS = 1500
_MAX_TIMER_MS = 2**31 - 1

Completion = Callable[[int, bool], None]
Started = Callable[[int], None]
BackendFactory = Callable[[QObject], tuple[QMediaPlayer, QAudioOutput] | None]


def _audio_available() -> bool:
    return (
        QMediaDevices is not None
        and os.environ.get("QT_QPA_PLATFORM", "").lower() not in {"offscreen", "minimal"}
        and bool(QMediaDevices.audioOutputs())
    )


def _create_backend(owner: QObject) -> tuple[QMediaPlayer, QAudioOutput] | None:
    if not _audio_available():
        return None
    player = QMediaPlayer()
    if not player.isAvailable():
        return None
    output = QAudioOutput(QMediaDevices.defaultAudioOutput())
    player.setAudioOutput(output)
    player.setParent(owner)
    output.setParent(owner)
    return player, output


@dataclass(slots=True)
class _Playback:
    id: int
    source: QUrl
    player: QMediaPlayer | QSoundEffect
    on_finished: Completion
    on_started: Started | None
    playing: bool = False
    source_attempted: bool = False


class VoicePlayer(QObject):
    """Scope each signal and timeout to the source that installed its callback.

    Use on the GUI thread. WAV voice lines share a dedicated sound effect.
    An injected player/output factory overrides backend selection for all files.
    """

    reports_playback_start = True

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        backend_factory: BackendFactory | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(parent)
        self._backend_factory = backend_factory
        self._logger = logger or _LOGGER
        self._backend: tuple[QMediaPlayer, QAudioOutput] | None = None
        self._wav_effect: QSoundEffect | None = None
        self._playback: _Playback | None = None
        self._utterance_id = 0
        self._connections = []
        self._timer: QTimer | None = None
        self._pending_detach: dict[int, tuple[QMediaPlayer | QSoundEffect, frozenset[QUrl]]] = {}

    @property
    def utterance_id(self) -> int:
        return self._utterance_id

    @property
    def busy(self) -> bool:
        return self._playback is not None

    def set_volume(self, volume: float) -> None:
        volume = max(0.0, min(1.0, volume))
        if self._wav_effect is not None:
            self._wav_effect.setVolume(volume)
        if self._backend is not None:
            self._backend[1].setVolume(volume)

    def _player_for(self, path: Path) -> QMediaPlayer | QSoundEffect | None:
        if path.suffix.lower() == ".wav" and self._backend_factory is None:
            if self._wav_effect is None and _audio_available():
                self._wav_effect = QSoundEffect(self)
            return self._wav_effect
        if self._backend is None:
            self._backend = (self._backend_factory or _create_backend)(self)
        return self._backend[0] if self._backend is not None else None

    def can_play(self, path: Path) -> bool:
        """Check whether a request can be attempted without replacing current playback."""
        try:
            return path.is_file() and self._player_for(path) is not None
        except Exception:
            self._logger.exception("Could not initialize voice playback")
            return False

    def play(
        self,
        path: Path,
        *,
        volume: float,
        duration_ms: int,
        on_finished: Completion,
        on_started: Started | None = None,
    ) -> int | None:
        """Replace playback and return its token once the backend accepts it.

        None means the caller should use its audio-unavailable fallback.
        The start callback receives the token when the backend begins playback.
        The completion callback receives the token and whether audio ended.
        """
        if self.busy:
            self.release_media()
            if self.busy:
                return None
        playback = None
        try:
            if not path.is_file():
                return None
            player = self._player_for(path)
            if player is None:
                return None
            self._utterance_id += 1
            token = self._utterance_id
            source = (
                _wav_source(path) if player is self._wav_effect else QUrl.fromLocalFile(str(path.absolute()))
            )
            playback = self._playback = _Playback(token, source, player, on_finished, on_started)
            self.set_volume(volume)
            if self._playback is not playback:
                return None
            if self._timer is None:
                self._timer = QTimer(self)
                self._timer.setSingleShot(True)
            self._connect(self._timer.timeout, lambda: self._timeout(token))
            self._timer.start(min(_MAX_TIMER_MS, max(1, duration_ms) + _PLAYBACK_GRACE_MS))

            if player is self._wav_effect:
                player.setLoopCount(1)
                if self._playback is not playback:
                    return None
                self._connect(player.playingChanged, lambda: self._wav_changed(token, playing_changed=True))
                self._connect(player.statusChanged, lambda: self._wav_changed(token, playing_changed=False))
                self._set_playback_source(playback)
            else:
                self._set_playback_source(playback)
                if self._playback is not playback:
                    return token
                self._connect(player.playbackStateChanged, lambda state: self._state_changed(token, state))
                self._connect(player.mediaStatusChanged, lambda status: self._status_changed(token, status))
                self._connect(player.errorOccurred, lambda err, msg: self._error(token, err, msg))
                if isinstance(player, QMediaPlayer) and player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia:
                    self.release_media()
                    return None
            # QSoundEffect queues play() while loading. A synchronous load error
            # may already have completed and released this utterance.
            if self._active(token) is not None:
                if (
                    isinstance(player, QMediaPlayer)
                    and player.mediaStatus() == QMediaPlayer.MediaStatus.LoadingMedia
                ):
                    pass
                else:
                    player.play()
        except Exception:
            self._logger.exception("Could not play voice clip %s", path)
            if playback is not None and self._playback is playback:
                self.release_media()
            return None
        return token

    def _set_playback_source(self, playback: _Playback) -> None:
        player, source = playback.player, playback.source
        previous = self._pending_detach.get(id(player))
        playback.source_attempted = True
        player.setSource(source)
        if previous is not None and self._pending_detach.get(id(player)) is previous:
            self._pending_detach.pop(id(player), None)

    def release_media(self, *, strict: bool = False) -> None:
        """Invalidate in-flight callbacks and drop the file handle immediately."""
        playback, self._playback = self._playback, None
        pending = None
        if playback is not None:
            key = id(playback.player)
            pending = self._pending_detach.get(key)
            if playback.source_attempted:
                # A failed source change can leave either source open.
                previous_sources = pending[1] if pending is not None else frozenset()
                pending = (playback.player, previous_sources | {playback.source})
                self._pending_detach[key] = pending
        if self._timer is not None:
            self._timer.stop()
        connections, self._connections = self._connections, []
        for signal, slot in connections:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                # A disposed Qt sender has already disconnected its signals.
                self._logger.debug("Voice signal was already disconnected", exc_info=True)
        if strict:
            if pending is not None:
                self._detach_source(pending)
            return
        for pending in tuple(self._pending_detach.values()):
            try:
                self._detach_source(pending)
            except Exception:
                self._logger.exception("Could not release voice media")

    def release_pending_pack_media(self, directory: Path) -> None:
        """Retry detaches that failed before the pack change, even for idle players."""
        for pending in tuple(self._pending_detach.values()):
            if any(path_in_pack(Path(source.toLocalFile()), directory) for source in pending[1]):
                self._detach_source(pending)

    def _detach_source(self, pending: tuple[QMediaPlayer | QSoundEffect, frozenset[QUrl]]) -> None:
        player, _ = pending
        _stop_and_clear_source(player)
        if self._pending_detach.get(id(player)) is pending:
            self._pending_detach.pop(id(player), None)

    def _connect(self, signal, slot: Callable) -> None:
        signal.connect(slot)
        self._connections.append((signal, slot))

    def _active(self, token: int) -> _Playback | None:
        playback = self._playback
        return playback if playback is not None and playback.id == token else None

    def _event_playback(self, token: int) -> _Playback | None:
        playback = self._active(token)
        if (
            playback is not None
            and (playback.player is self._wav_effect or isinstance(playback.player, QMediaPlayer))
            and playback.player.source() != playback.source
        ):
            return None
        return playback

    def _wav_changed(self, token: int, *, playing_changed: bool) -> None:
        playback = self._event_playback(token)
        if playback is None:
            return
        status = playback.player.status()
        if status == QSoundEffect.Status.Error:
            self._logger.warning("Could not load WAV voice clip %s", playback.source.toLocalFile())
            self._finish(token, success=False)
        elif status == QSoundEffect.Status.Ready:
            if playback.player.isPlaying():
                self._mark_started(playback)
            elif playing_changed and playback.playing:
                self._finish(token, success=True)

    def _state_changed(self, token: int, state: QMediaPlayer.PlaybackState) -> None:
        playback = self._event_playback(token)
        if playback is None:
            return
        player = playback.player
        if isinstance(player, QMediaPlayer) and player.playbackState() != state:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._mark_started(playback)

    def _mark_started(self, playback: _Playback) -> None:
        if playback.playing:
            return
        playback.playing = True
        if self._timer is not None:
            # Give a cold load the full playback allowance after audio starts.
            self._timer.start()
        if playback.on_started is not None:
            playback.on_started(playback.id)

    def _status_changed(self, token: int, status: QMediaPlayer.MediaStatus) -> None:
        playback = self._event_playback(token)
        if playback is None:
            return
        player = playback.player
        if isinstance(player, QMediaPlayer) and player.mediaStatus() != status:
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            if not playback.playing:
                player.play()
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._finish(token, success=True)
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._finish(token, success=False)

    def _error(self, token: int, error: QMediaPlayer.Error, message: str) -> None:
        playback = self._event_playback(token)
        if playback is None or error == QMediaPlayer.Error.NoError:
            return
        player = playback.player
        if isinstance(player, QMediaPlayer) and player.error() != error:
            return
        self._logger.warning("Voice playback failed: %s", message)
        self._finish(token, success=False)

    def _timeout(self, token: int) -> None:
        playback = self._active(token)
        if playback is not None:
            self._finish(token, success=playback.player is not self._wav_effect and playback.playing)

    def _finish(self, token: int, *, success: bool) -> None:
        playback = self._active(token)
        if playback is None:
            return
        self.release_media()
        playback.on_finished(token, success)

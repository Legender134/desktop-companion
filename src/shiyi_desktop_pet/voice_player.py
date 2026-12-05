"""On-demand Qt audio playback for the independent voice channel."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from PySide6.QtCore import QObject, QTimer, QUrl

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer
except (ImportError, OSError):  # pragma: no cover - Qt multimedia may be unavailable
    QAudioOutput = QMediaDevices = QMediaPlayer = None


_LOGGER = logging.getLogger(__name__)
_PLAYBACK_GRACE_MS = 1500
_MAX_TIMER_MS = 2**31 - 1

Completion = Callable[[int, bool], None]
BackendFactory = Callable[[QObject], tuple[QMediaPlayer, QAudioOutput] | None]


def _create_backend(owner: QObject) -> tuple[QMediaPlayer, QAudioOutput] | None:
    if QMediaPlayer is None or os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}:
        return None
    if not QMediaDevices.audioOutputs():
        return None
    player = QMediaPlayer()
    if not player.isAvailable():
        return None
    output = QAudioOutput()
    player.setAudioOutput(output)
    player.setParent(owner)
    output.setParent(owner)
    return player, output


@dataclass(slots=True)
class _Playback:
    id: int
    source: QUrl
    player: QMediaPlayer
    on_finished: Completion
    playing: bool = False


class VoicePlayer(QObject):
    """Scope each signal and timeout to the source that installed its callback.

    The optional backend factory returns a connected, Qt-shaped player/output
    pair. The factory is called on first playback and the pair is reused.
    """

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        backend_factory: BackendFactory | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(parent)
        self._create_backend = backend_factory or _create_backend
        self._logger = logger or _LOGGER
        self._backend: tuple[QMediaPlayer, QAudioOutput] | None = None
        self._playback: _Playback | None = None
        self._utterance_id = 0
        self._connections = []
        self._timer: QTimer | None = None

    @property
    def utterance_id(self) -> int:
        return self._utterance_id

    @property
    def busy(self) -> bool:
        return self._playback is not None

    def set_volume(self, volume: float) -> None:
        if self._backend is not None:
            self._backend[1].setVolume(max(0.0, min(1.0, volume)))

    def play(
        self,
        path: Path,
        *,
        volume: float,
        duration_ms: int,
        on_finished: Completion,
    ) -> int | None:
        """Replace playback and return its token once the backend accepts it.

        None means the caller should use its audio-unavailable fallback.
        The completion callback receives the token and whether audio ended.
        """
        if self.busy:
            self.release_media()
        try:
            if not path.is_file():
                return None
            if self._backend is None:
                self._backend = self._create_backend(self)
            if self._backend is None:
                return None
            player, _ = self._backend
            self._utterance_id += 1
            token = self._utterance_id
            source = QUrl.fromLocalFile(str(path.absolute()))
            self._playback = _Playback(token, source, player, on_finished)
            self.set_volume(volume)
            # Source replacement may synchronously report the former source's
            # teardown. The former callbacks have already been disconnected.
            player.setSource(source)
            self._connect(player.playbackStateChanged, lambda state: self._state_changed(token, state))
            self._connect(player.mediaStatusChanged, lambda status: self._status_changed(token, status))
            self._connect(player.errorOccurred, lambda error, message: self._error(token, error, message))
            if isinstance(player, QMediaPlayer) and player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia:
                self.release_media()
                return None

            if self._timer is None:
                self._timer = QTimer(self)
                self._timer.setSingleShot(True)
            self._connect(self._timer.timeout, lambda: self._timeout(token))
            self._timer.start(min(_MAX_TIMER_MS, max(1, duration_ms) + _PLAYBACK_GRACE_MS))
            player.play()
        except Exception:
            self._logger.exception("Could not play voice clip %s", path)
            self.release_media()
            return None
        return token

    def release_media(self) -> None:
        """Invalidate in-flight callbacks and drop the file handle immediately."""
        self._playback = None
        if self._timer is not None:
            self._timer.stop()
        connections, self._connections = self._connections, []
        for signal, slot in connections:
            try:
                signal.disconnect(slot)
            except (RuntimeError, TypeError):
                # A disposed Qt sender has already disconnected its signals.
                self._logger.debug("Voice signal was already disconnected", exc_info=True)
        if self._backend is not None:
            player, _ = self._backend
            try:
                try:
                    player.stop()
                finally:
                    player.setSource(QUrl())
            except Exception:
                self._logger.exception("Could not release voice media")

    def _connect(self, signal, slot: Callable) -> None:
        signal.connect(slot)
        self._connections.append((signal, slot))

    def _active(self, token: int) -> _Playback | None:
        playback = self._playback
        return playback if playback is not None and playback.id == token else None

    def _event_playback(self, token: int) -> _Playback | None:
        playback = self._active(token)
        if (
            playback is not None and isinstance(playback.player, QMediaPlayer)
            and playback.player.source() != playback.source
        ):
            return None
        return playback

    def _state_changed(self, token: int, state: QMediaPlayer.PlaybackState) -> None:
        playback = self._event_playback(token)
        if playback is None:
            return
        player = playback.player
        if isinstance(player, QMediaPlayer) and player.playbackState() != state:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            playback.playing = True

    def _status_changed(self, token: int, status: QMediaPlayer.MediaStatus) -> None:
        playback = self._event_playback(token)
        if playback is None:
            return
        player = playback.player
        if isinstance(player, QMediaPlayer) and player.mediaStatus() != status:
            return
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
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
            self._finish(token, success=playback.playing)

    def _finish(self, token: int, *, success: bool) -> None:
        playback = self._active(token)
        if playback is None:
            return
        self.release_media()
        playback.on_finished(token, success)

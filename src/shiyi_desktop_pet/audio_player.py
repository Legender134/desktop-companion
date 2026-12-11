"""Lightweight QtMultimedia action sound player for desktop-pet clips."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from pathlib import Path

from PySide6.QtCore import QObject, QThread, QUrl

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer, QSoundEffect
except Exception:  # pragma: no cover - optional multimedia backend fallback
    QAudioOutput = None  # type: ignore[assignment]
    QMediaDevices = None  # type: ignore[assignment]
    QMediaPlayer = None  # type: ignore[assignment]
    QSoundEffect = None  # type: ignore[assignment]


_LOGGER = logging.getLogger(__name__)


def path_in_pack(path: Path, directory: Path) -> bool:
    try:
        return path.resolve().is_relative_to(directory)
    except OSError:
        return path.absolute().is_relative_to(directory)


def _wav_source(path: Path) -> QUrl:
    """Key Qt's shared WAV cache by file identity, including after a pack swap."""
    info = path.stat()
    source = QUrl.fromLocalFile(str(path.absolute()))
    source.setFragment(f"{info.st_dev}-{info.st_ino}-{info.st_mtime_ns}-{info.st_size}")
    return source


class ActionAudioPlayer:
    """Play optional per-action sound clips without blocking animation playback."""

    def __init__(
        self,
        parent: QObject | None = None,
        *,
        enabled: bool = True,
        logger: logging.Logger | None = None,
    ) -> None:
        self._parent = parent
        self._enabled = bool(enabled)
        self._logger = logger or _LOGGER
        self._backend_available: bool | None = None
        self._wav_effects: dict[Path, QSoundEffect] = {}
        self._active_wav: object | None = None
        self._media_player: object | None = None
        self._audio_output: object | None = None
        self._pending_media_play: bool = False
        self._active_media = False
        self._active_path: Path | None = None
        self._path_blocked: Callable[[Path], bool] | None = None
        self._on_finished: Callable[[], None] | None = None
        self._playback_token = 0
        self._playback_finished: Callable[[], None] | None = None
        self._connections: list[tuple[object, Callable]] = []

    def set_finished_callback(self, callback: Callable[[], None]) -> None:
        """Notify the playback owner when its sound stops or finishes."""
        self._on_finished = callback

    @staticmethod
    def _detect_backend() -> bool:
        if QSoundEffect is None and QMediaPlayer is None:
            return False
        if os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}:
            return False
        if QMediaDevices is not None:
            try:
                if not QMediaDevices.audioOutputs():
                    return False
            except Exception:
                return False
        return True

    @property
    def enabled(self) -> bool:
        return self._enabled

    def set_enabled(self, enabled: bool) -> None:
        self._enabled = bool(enabled)
        if not self._enabled:
            self.stop()

    def _has_backend(self) -> bool:
        if self._backend_available is None:
            self._backend_available = self._detect_backend()
        return self._backend_available

    def can_play(self, path: Path) -> bool:
        path = Path(path)
        return (
            self._enabled and (self._path_blocked is None or not self._path_blocked(path))
            and path.is_file() and self._has_backend()
        )

    def preload(self, path: Path) -> None:
        """Start Qt's asynchronous WAV load on the owning object's thread."""
        if not self._enabled or QSoundEffect is None:
            return
        if self._parent is not None and QThread.currentThread() != self._parent.thread():
            self._logger.warning("Action WAV warmup requested outside its Qt owner thread")
            return
        resolved = Path(path)
        if resolved.suffix.lower() != ".wav" or not self.can_play(resolved):
            return
        self._get_or_create_wav_effect(resolved)

    def prepare_wav_cache(self, paths: Iterable[Path]) -> dict[Path, QSoundEffect]:
        """Warm up a replacement cache while leaving current playback running."""
        prepared: dict[Path, QSoundEffect] = {}
        if not self._enabled or QSoundEffect is None:
            return prepared
        temporary_owner = QObject()
        try:
            for path in paths:
                if path.suffix.lower() != ".wav" or path in prepared:
                    continue
                if not self._has_backend():
                    break
                if not path.is_file():
                    raise FileNotFoundError(f"action audio file is unavailable: {path}")
                prepared[path] = self._create_wav_effect(path, temporary_owner)
            for effect in prepared.values():
                effect.setParent(self._parent)
        except BaseException:
            self.discard_wav_cache(prepared)
            raise
        finally:
            temporary_owner.deleteLater()
        return prepared

    def discard_wav_cache(self, prepared: dict[Path, QSoundEffect]) -> None:
        """Release a cache that is no longer needed."""
        for effect in prepared.values():
            self._dispose_wav_effect(effect)
        prepared.clear()

    def install_wav_cache(self, prepared: dict[Path, QSoundEffect]) -> None:
        """Replace the active cache after the pet change has been committed."""
        self.stop()
        previous, self._wav_effects = self._wav_effects, prepared
        self.discard_wav_cache(previous)

    def play(
        self,
        path: Path,
        *,
        volume: float = 0.75,
        loop: bool = False,
    ) -> bool:
        resolved = Path(path)
        if self._path_blocked is not None and self._path_blocked(resolved):
            return False
        self.stop()
        if not self.can_play(resolved):
            return False
        token = self._playback_token
        clamped_volume = max(0.0, min(1.0, float(volume)))
        try:
            if resolved.suffix.lower() == ".wav" and QSoundEffect is not None:
                effect = self._get_or_create_wav_effect(resolved)
                if effect is None:
                    return False
                effect.setVolume(clamped_volume)
                effect.setLoopCount(
                    QSoundEffect.Loop.Infinite if loop else 1
                )
                self._active_wav = effect
                self._active_path = resolved
                self._playback_finished = self._on_finished
                if hasattr(effect, "playingChanged"):
                    self._connect(effect.playingChanged, lambda: self._on_wav_playing_changed(effect, token))
                    self._connect(effect.statusChanged, lambda: self._on_wav_status_changed(effect, token))
                effect.play()
                if (
                    hasattr(effect, "isPlaying")
                    and not effect.isPlaying()
                    and effect.status() != QSoundEffect.Status.Loading
                ):
                    self._finish_wav(effect, token)
                return self._playback_token == token and self._active_wav is effect
            if QMediaPlayer is not None and QAudioOutput is not None:
                player, output = self._ensure_media_player()
                output.setVolume(clamped_volume)
                player.setLoops(
                    QMediaPlayer.Loops.Infinite if loop else 1
                )
                self._active_media = True
                self._active_path = resolved
                self._playback_finished = self._on_finished
                self._pending_media_play = True
                source = QUrl.fromLocalFile(str(resolved.absolute()))
                if hasattr(player, "mediaStatusChanged"):
                    self._connect(player.mediaStatusChanged, lambda status: self._on_media_status_changed(
                        player, source, token, status,
                    ))
                    self._connect(player.errorOccurred, lambda err, msg: self._on_media_error(
                        player, source, token, err,
                    ))
                player.setSource(source)
                if player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia:
                    self._finish_media(token)
                elif player.mediaStatus() != QMediaPlayer.MediaStatus.LoadingMedia:
                    self._start_pending_media(token)
                return self._playback_token == token and self._active_media
        except Exception as error:
            self._logger.warning("Could not play action audio %s: %s", resolved, error)
            if token == self._playback_token:
                self.stop()
        return False

    def stop(self) -> None:
        self._stop(notify=True)

    def _stop(self, *, notify: bool) -> None:
        effect, self._active_wav = self._active_wav, None
        self._active_media = False
        self._pending_media_play = False
        callback = self._retire_playback()
        if effect is not None:
            try:
                effect.stop()
            except Exception:
                pass
        if self._media_player is not None:
            try:
                self._media_player.stop()
            except Exception:
                pass
        if notify and callback is not None:
            callback()

    def _connect(self, signal, callback: Callable) -> None:
        signal.connect(callback)
        self._connections.append((signal, callback))

    def _retire_playback(self) -> Callable[[], None] | None:
        self._playback_token += 1
        self._active_path = None
        connections, self._connections = self._connections, []
        for signal, callback in connections:
            try:
                signal.disconnect(callback)
            except (RuntimeError, TypeError):
                self._logger.debug("Action audio signal was already disconnected", exc_info=True)
        callback, self._playback_finished = self._playback_finished, None
        return callback

    def _finish_wav(self, effect: QSoundEffect, token: int) -> None:
        if token == self._playback_token and self._active_wav is effect:
            self._active_wav = None
            callback = self._retire_playback()
            if callback is not None:
                callback()

    def _on_wav_playing_changed(self, effect: QSoundEffect, token: int) -> None:
        if token == self._playback_token and not effect.isPlaying():
            self._finish_wav(effect, token)

    def _on_wav_status_changed(self, effect: QSoundEffect, token: int) -> None:
        # Qt can emit Ready before it starts a play requested during Loading.
        if token == self._playback_token and effect.status() == QSoundEffect.Status.Error:
            self._finish_wav(effect, token)

    def clear_cache(self) -> None:
        self.stop()
        if self._media_player is not None:
            try:
                self._media_player.setSource(QUrl())
            except Exception:
                self._logger.exception("Could not release action audio media")
        self.discard_wav_cache(self._wav_effects)

    def release_pack_media(self, directory: Path, path_blocked: Callable[[Path], bool]) -> None:
        self._path_blocked = path_blocked
        if self._active_path is not None and path_in_pack(self._active_path, directory):
            self._stop(notify=False)
        if self._media_player is not None:
            source = self._media_player.source()
            if source.isLocalFile() and path_in_pack(Path(source.toLocalFile()), directory):
                try:
                    self._media_player.setSource(QUrl())
                except (RuntimeError, OSError):
                    self._logger.exception("Could not release action audio media")
        for path in tuple(self._wav_effects):
            if path_in_pack(path, directory):
                self._dispose_wav_effect(self._wav_effects.pop(path))

    def _dispose_wav_effect(self, effect: QSoundEffect) -> None:
        try:
            try:
                effect.stop()
                effect.setSource(QUrl())
            finally:
                effect.setParent(None)
        except Exception:
            self._logger.exception("Could not detach action sound effect")
        finally:
            try:
                effect.deleteLater()
            except RuntimeError:
                # Qt may already have disposed of a child with its parent.
                pass
            except Exception:
                self._logger.exception("Could not release action sound effect")

    def _create_wav_effect(self, path: Path, parent: QObject | None) -> QSoundEffect:
        effect = QSoundEffect(parent)
        try:
            effect.setSource(_wav_source(path))
        except BaseException:
            self._dispose_wav_effect(effect)
            raise
        return effect

    def _get_or_create_wav_effect(self, path: Path) -> object | None:
        effect = self._wav_effects.get(path)
        if effect is not None:
            return effect
        if QSoundEffect is None:
            return None
        try:
            effect = self._create_wav_effect(path, self._parent)
            self._wav_effects[path] = effect
            return effect
        except Exception as error:
            self._logger.warning("Could not initialize sound effect %s: %s", path, error)
            return None

    def _ensure_media_player(self) -> tuple[object, object]:
        if self._media_player is None or self._audio_output is None:
            player = QMediaPlayer(self._parent)
            output = (
                QAudioOutput(QMediaDevices.defaultAudioOutput(), self._parent)
                if QMediaDevices is not None
                else QAudioOutput(self._parent)
            )
            player.setAudioOutput(output)
            self._media_player = player
            self._audio_output = output
        return self._media_player, self._audio_output

    def _on_media_status_changed(self, player: QMediaPlayer, source: QUrl, token: int, status: object) -> None:
        if token != self._playback_token or player.source() != source or player.mediaStatus() != status:
            return
        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self._start_pending_media(token)
        elif status in (QMediaPlayer.MediaStatus.EndOfMedia, QMediaPlayer.MediaStatus.InvalidMedia):
            self._finish_media(token)

    def _start_pending_media(self, token: int) -> None:
        if (
            token == self._playback_token and self._pending_media_play
            and self._enabled and self._media_player is not None
        ):
            self._pending_media_play = False
            self._media_player.play()

    def _on_media_error(self, player: QMediaPlayer, source: QUrl, token: int, error: object) -> None:
        if (
            token == self._playback_token and player.source() == source
            and error != QMediaPlayer.Error.NoError and player.error() == error
        ):
            self._finish_media(token)

    def _finish_media(self, token: int) -> None:
        if token == self._playback_token and self._active_media:
            self._pending_media_play = False
            self._active_media = False
            callback = self._retire_playback()
            if callback is not None:
                callback()

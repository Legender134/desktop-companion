"""Lightweight QtMultimedia action sound player for desktop-pet clips."""

from __future__ import annotations

import logging
import os
from collections.abc import Callable, Iterable
from pathlib import Path
from time import monotonic

from PySide6.QtCore import QCoreApplication, QObject, QThread, QTimer, QUrl

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer, QSoundEffect
except Exception:  # pragma: no cover - optional multimedia backend fallback
    QAudioOutput = None  # type: ignore[assignment]
    QMediaDevices = None  # type: ignore[assignment]
    QMediaPlayer = None  # type: ignore[assignment]
    QSoundEffect = None  # type: ignore[assignment]


_LOGGER = logging.getLogger(__name__)
_BACKEND_RETRY_SECONDS = 5.0
_WAV_RETRY_SECONDS = 2.0
_START_TIMEOUT_MS = 2_000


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


def _stop_and_clear_source(player: QMediaPlayer | QSoundEffect) -> None:
    """Release the source even when stopping playback raises."""
    try:
        player.stop()
    finally:
        player.setSource(QUrl())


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
        self._backend_retry_at = 0.0
        self._media_devices: QMediaDevices | None = None
        self._wav_retry_at: dict[Path, float] = {}
        self._wav_effects: dict[Path, QSoundEffect] = {}
        self._active_wav: object | None = None
        self._media_player: object | None = None
        self._audio_output: object | None = None
        self._pending_media_play: bool = False
        self._active_media: QMediaPlayer | None = None
        self._active_path: Path | None = None
        self._path_blocked: Callable[[Path], bool] | None = None
        self._on_finished: Callable[[], None] | None = None
        self._playback_token = 0
        self._playback_finished: Callable[[], None] | None = None
        self._connections: list[tuple[object, Callable]] = []
        self._start_timer: QTimer | None = None
        self._start_timeout: Callable[[], None] | None = None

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
        if enabled and not self._enabled:
            self._invalidate_backend()
        self._enabled = bool(enabled)
        if not self._enabled:
            self.stop()

    def _has_backend(self) -> bool:
        if self._backend_available is None or (
            not self._backend_available and monotonic() >= self._backend_retry_at
        ):
            self._watch_audio_devices()
            if self._detect_backend():
                self._backend_available = True
            else:
                self._mark_backend_unavailable()
        return self._backend_available

    def _watch_audio_devices(self) -> None:
        if (
            self._media_devices is not None or QMediaDevices is None
            or QCoreApplication.instance() is None
            or os.environ.get("QT_QPA_PLATFORM", "").lower() in {"offscreen", "minimal"}
        ):
            return
        try:
            devices = QMediaDevices(self._parent)
            devices.audioOutputsChanged.connect(self._invalidate_backend)
            self._media_devices = devices
        except (RuntimeError, OSError):
            self._logger.debug("Could not subscribe to audio device changes", exc_info=True)

    def _invalidate_backend(self) -> None:
        self._backend_available = None
        self._backend_retry_at = 0.0

    def _mark_backend_unavailable(self) -> None:
        self._backend_available = False
        self._backend_retry_at = monotonic() + _BACKEND_RETRY_SECONDS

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
        while prepared:
            _, effect = prepared.popitem()
            self._dispose_wav_effect(effect)

    def install_wav_cache(self, prepared: dict[Path, QSoundEffect]) -> None:
        """Replace the active cache after the pet change has been committed."""
        self.stop()
        previous, self._wav_effects = self._wav_effects, prepared
        self.discard_wav_cache(previous)
        self._wav_retry_at.clear()
        for path, effect in tuple(prepared.items()):
            self._watch_wav_error(path, effect)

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
        previous_token = self._playback_token
        self.stop()
        if self._playback_token != previous_token + 1 or not self.can_play(resolved):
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
                reports_state = hasattr(effect, "status") and hasattr(effect, "isPlaying")
                ready_before_play = reports_state and effect.status() == QSoundEffect.Status.Ready
                if reports_state:
                    read_source = getattr(effect, "source", None)
                    source = read_source() if callable(read_source) else None
                    self._arm_start_timeout(
                        effect, source, token,
                        lambda: effect.status() == QSoundEffect.Status.Ready and effect.isPlaying(),
                    )
                effect.play()
                if reports_state:
                    self._on_wav_status_changed(effect, token)
                    if (
                        ready_before_play and token == self._playback_token
                        and effect.status() == QSoundEffect.Status.Ready and not effect.isPlaying()
                    ):
                        self._finish_wav(effect, token)
                return self._playback_token == token and self._active_wav is effect
            if QMediaPlayer is not None and QAudioOutput is not None:
                player, output = self._ensure_media_player()
                output.setVolume(clamped_volume)
                player.setLoops(
                    QMediaPlayer.Loops.Infinite if loop else 1
                )
                self._active_media = player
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
                if hasattr(player, "playbackStateChanged"):
                    self._connect(player.playbackStateChanged, lambda state: self._on_media_playback_state(
                        player, source, token, state,
                    ))
                self._arm_start_timeout(
                    player, source, token,
                    lambda: self._media_reports_playing(player),
                )
                player.setSource(source)
                if player.mediaStatus() == QMediaPlayer.MediaStatus.InvalidMedia:
                    self._finish_media(token)
                elif player.mediaStatus() != QMediaPlayer.MediaStatus.LoadingMedia:
                    self._start_pending_media(token)
                return self._playback_token == token and self._active_media is player
        except Exception as error:
            self._logger.warning("Could not play action audio %s: %s", resolved, error)
            if token == self._playback_token:
                self.stop()
        return False

    def stop(self) -> None:
        effect = self._active_wav
        media = self._active_media if self._active_media is not None else self._media_player
        callback = self._retire_active_playback()
        retired_token = self._playback_token
        for backend in (effect, media):
            if backend is None or retired_token != self._playback_token:
                continue
            try:
                backend.stop()
            except Exception:
                # A failed stop during Loading must not let a late start play
                # after its slot has been returned to the arbiter.
                if retired_token == self._playback_token:
                    try:
                        backend.setSource(QUrl())
                    except Exception:
                        self._logger.exception("Could not stop or detach action audio")
        if callback is not None:
            callback()

    def _retire_active_playback(self) -> Callable[[], None] | None:
        self._active_wav = None
        self._active_media = None
        self._pending_media_play = False
        return self._retire_playback()

    def _connect(self, signal, callback: Callable) -> None:
        signal.connect(callback)
        self._connections.append((signal, callback))

    def _retire_playback(self) -> Callable[[], None] | None:
        self._playback_token += 1
        self._active_path = None
        self._cancel_start_timeout()
        connections, self._connections = self._connections, []
        for signal, callback in connections:
            try:
                signal.disconnect(callback)
            except (RuntimeError, TypeError):
                self._logger.debug("Action audio signal was already disconnected", exc_info=True)
        callback, self._playback_finished = self._playback_finished, None
        return callback

    def _arm_start_timeout(self, player, source, token: int, started: Callable[[], bool]) -> None:
        if self._start_timer is None:
            self._start_timer = QTimer(self._parent)
            self._start_timer.setSingleShot(True)

        def expire() -> None:
            if (
                self._start_timeout is not expire or self._playback_token != token
                or (self._active_wav is not player and self._active_media is not player)
            ):
                return
            matches_source = True
            has_started = False
            try:
                matches_source = source is None or player.source() == source
                has_started = matches_source and started()
            except (RuntimeError, OSError):
                self._logger.debug("Could not read action audio startup state", exc_info=True)
            if self._start_timeout is not expire:
                return
            if not matches_source:
                callback = self._retire_active_playback()
                if callback is not None:
                    callback()
            elif has_started:
                self._cancel_start_timeout()
            else:
                self.stop()

        self._start_timeout = expire
        self._start_timer.timeout.connect(expire)
        self._start_timer.start(_START_TIMEOUT_MS)

    def _cancel_start_timeout(self) -> None:
        expire, self._start_timeout = self._start_timeout, None
        if expire is not None:
            try:
                self._start_timer.stop()
                self._start_timer.timeout.disconnect(expire)
            except (RuntimeError, TypeError):
                self._logger.debug("Action audio startup timer was already disposed", exc_info=True)

    def _finish_wav(self, effect: QSoundEffect, token: int) -> None:
        if token == self._playback_token and self._active_wav is effect:
            self._active_wav = None
            callback = self._retire_playback()
            if callback is not None:
                callback()

    def _on_wav_playing_changed(self, effect: QSoundEffect, token: int) -> None:
        self._on_wav_status_changed(effect, token)
        if token == self._playback_token and self._start_timeout is None and not effect.isPlaying():
            self._finish_wav(effect, token)

    def _on_wav_status_changed(self, effect: QSoundEffect, token: int) -> None:
        if token != self._playback_token or self._active_wav is not effect:
            return
        status = effect.status()
        if status == QSoundEffect.Status.Error:
            self._evict_wav_error(self._active_path, effect)
        elif status == QSoundEffect.Status.Ready and effect.isPlaying():
            self._cancel_start_timeout()

    def clear_cache(self) -> None:
        if self._backend_available is False:
            self._invalidate_backend()
        self.stop()
        if self._media_player is not None:
            try:
                self._media_player.setSource(QUrl())
            except Exception:
                self._logger.exception("Could not release action audio media")
        self.discard_wav_cache(self._wav_effects)
        self._wav_retry_at.clear()

    def release_pack_media(self, directory: Path, path_blocked: Callable[[Path], bool]) -> None:
        self._path_blocked = path_blocked
        if self._active_path is not None and path_in_pack(self._active_path, directory):
            # The arbiter retains its slot and will restart it after rollback.
            self._retire_active_playback()
        errors = []
        if self._media_player is not None:
            try:
                source = self._media_player.source()
                if source.isLocalFile() and path_in_pack(Path(source.toLocalFile()), directory):
                    _stop_and_clear_source(self._media_player)
            except Exception as error:
                errors.append(error)
        for path in tuple(self._wav_effects):
            if path_in_pack(path, directory):
                effect = self._wav_effects.pop(path)
                try:
                    stop_error = self._dispose_wav_effect(effect, strict=True)
                except Exception as error:
                    self._wav_effects[path] = effect
                    errors.append(error)
                else:
                    if stop_error is not None:
                        errors.append(stop_error)
        if errors:
            raise errors[0]

    def _dispose_wav_effect(self, effect: QSoundEffect, *, strict: bool = False) -> Exception | None:
        stop_error = None
        try:
            effect.stop()
        except Exception as error:
            stop_error = error
            if not strict:
                self._logger.exception("Could not stop action sound effect")
        try:
            effect.setSource(QUrl())
        except Exception:
            if strict:
                # Keep the effect available for another release attempt or rollback.
                raise
            self._logger.exception("Could not clear action sound effect")
        try:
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
        # The source is closed. A stop failure still aborts strict handoffs,
        # but rollback should create a fresh sound effect.
        return stop_error

    def _create_wav_effect(self, path: Path, parent: QObject | None) -> QSoundEffect:
        effect = QSoundEffect(parent)
        try:
            effect.setSource(_wav_source(path))
        except BaseException:
            self._dispose_wav_effect(effect)
            raise
        return effect

    def _watch_wav_error(self, path: Path, effect: QSoundEffect) -> None:
        if hasattr(effect, "statusChanged"):
            effect.statusChanged.connect(lambda: self._evict_wav_error(path, effect))
        self._evict_wav_error(path, effect)

    def _evict_wav_error(self, path: Path, effect: QSoundEffect) -> bool:
        if (self._wav_effects.get(path) is not effect or not hasattr(effect, "status")
                or effect.status() != QSoundEffect.Status.Error):
            return False
        del self._wav_effects[path]
        self._wav_retry_at[path] = monotonic() + _WAV_RETRY_SECONDS
        if self._active_wav is effect:
            self._finish_wav(effect, self._playback_token)
        self._dispose_wav_effect(effect)
        return True

    def _get_or_create_wav_effect(self, path: Path) -> object | None:
        effect = self._wav_effects.get(path)
        if effect is not None:
            if self._evict_wav_error(path, effect):
                return None
            # A strict detach may have cleared the native source before raising.
            # Rebind only after the directory is open for playback again.
            read_source = getattr(effect, "source", None)
            source = read_source() if callable(read_source) else None
            if isinstance(source, QUrl) and source.isEmpty():
                effect.setSource(_wav_source(path))
            return self._wav_effects.get(path)
        if QSoundEffect is None or monotonic() < self._wav_retry_at.get(path, 0):
            return None
        try:
            effect = self._create_wav_effect(path, self._parent)
            self._wav_retry_at.pop(path, None)
            self._wav_effects[path] = effect
            self._watch_wav_error(path, effect)
            return self._wav_effects.get(path)
        except Exception as error:
            self._logger.warning("Could not initialize sound effect %s: %s", path, error)
            return None

    def _ensure_media_player(self) -> tuple[object, object]:
        if self._media_player is None or self._audio_output is None:
            player = output = None
            try:
                player = QMediaPlayer(self._parent)
                if not player.isAvailable():
                    raise RuntimeError("Audio media backend is unavailable")
                output = (
                    QAudioOutput(QMediaDevices.defaultAudioOutput(), self._parent)
                    if QMediaDevices is not None
                    else QAudioOutput(self._parent)
                )
                player.setAudioOutput(output)
            except Exception:
                self._mark_backend_unavailable()
                if output is not None:
                    output.deleteLater()
                if player is not None:
                    player.deleteLater()
                raise
            self._media_player = player
            self._audio_output = output
        return self._media_player, self._audio_output

    @staticmethod
    def _media_reports_playing(player: QMediaPlayer, state: object | None = None) -> bool:
        read_state = getattr(player, "playbackState", None)
        return (read_state() if read_state is not None else state) == QMediaPlayer.PlaybackState.PlayingState

    def _on_media_playback_state(self, player: QMediaPlayer, source: QUrl, token: int, state: object) -> None:
        if token != self._playback_token or self._active_media is not player or player.source() != source:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState and self._media_reports_playing(player, state):
            self._cancel_start_timeout()
        elif state == QMediaPlayer.PlaybackState.StoppedState and self._start_timeout is None:
            # EndOfMedia may follow StoppedState in the same event turn.
            def confirm() -> None:
                if (token == self._playback_token and self._active_media is player
                        and player.source() == source and player.playbackState() == state):
                    self._finish_media(token)

            QTimer.singleShot(0, self._start_timer, confirm)

    def _on_media_status_changed(self, player: QMediaPlayer, source: QUrl, token: int, status: object) -> None:
        if (
            token != self._playback_token or self._active_media is not player
            or player.source() != source or player.mediaStatus() != status
        ):
            return
        if status in (QMediaPlayer.MediaStatus.LoadedMedia, QMediaPlayer.MediaStatus.BufferedMedia):
            self._start_pending_media(token)
        elif status in (QMediaPlayer.MediaStatus.EndOfMedia, QMediaPlayer.MediaStatus.InvalidMedia):
            self._finish_media(token)

    def _start_pending_media(self, token: int) -> None:
        player = self._active_media
        if (
            token == self._playback_token and self._pending_media_play
            and self._enabled and player is not None
        ):
            self._pending_media_play = False
            try:
                player.play()
                if token == self._playback_token and self._media_reports_playing(player):
                    self._cancel_start_timeout()
            except Exception:
                self._logger.exception("Could not start action audio media")
                if token == self._playback_token:
                    self.stop()

    def _on_media_error(self, player: QMediaPlayer, source: QUrl, token: int, error: object) -> None:
        if (
            token == self._playback_token and self._active_media is player and player.source() == source
            and error != QMediaPlayer.Error.NoError and player.error() == error
        ):
            self._finish_media(token)

    def _finish_media(self, token: int) -> None:
        if token == self._playback_token and self._active_media is not None:
            callback = self._retire_active_playback()
            if callback is not None:
                callback()

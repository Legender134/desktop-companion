"""Lightweight QtMultimedia action sound player for desktop-pet clips."""

from __future__ import annotations

import logging
import os
from collections.abc import Iterable
from pathlib import Path

from PySide6.QtCore import QObject, QUrl

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer, QSoundEffect
except Exception:  # pragma: no cover - optional multimedia backend fallback
    QAudioOutput = None  # type: ignore[assignment]
    QMediaDevices = None  # type: ignore[assignment]
    QMediaPlayer = None  # type: ignore[assignment]
    QSoundEffect = None  # type: ignore[assignment]


_LOGGER = logging.getLogger(__name__)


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

    def preload(self, path: Path) -> None:
        """Warm up a WAV QSoundEffect so playback starts with minimal latency."""
        if not self._enabled or QSoundEffect is None:
            return
        resolved = Path(path)
        if resolved.suffix.lower() != ".wav" or not resolved.is_file() or not self._has_backend():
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
    ) -> None:
        self.stop()
        if not self._enabled:
            return
        resolved = Path(path)
        if not resolved.is_file() or not self._has_backend():
            return
        clamped_volume = max(0.0, min(1.0, float(volume)))
        try:
            if resolved.suffix.lower() == ".wav" and QSoundEffect is not None:
                effect = self._get_or_create_wav_effect(resolved)
                if effect is None:
                    return
                effect.setVolume(clamped_volume)
                effect.setLoopCount(
                    QSoundEffect.Loop.Infinite if loop else 1
                )
                effect.play()
                self._active_wav = effect
                return
            if QMediaPlayer is not None and QAudioOutput is not None:
                player, output = self._ensure_media_player()
                output.setVolume(clamped_volume)
                player.setLoops(
                    QMediaPlayer.Loops.Infinite if loop else 1
                )
                self._pending_media_play = True
                player.setSource(QUrl.fromLocalFile(str(resolved)))
                status = player.mediaStatus() if hasattr(player, "mediaStatus") else None
                if status is None or status != QMediaPlayer.MediaStatus.LoadingMedia:
                    player.play()
        except Exception as error:
            self._logger.warning("Could not play action audio %s: %s", resolved, error)

    def stop(self) -> None:
        self._pending_media_play = False
        if self._active_wav is not None:
            try:
                self._active_wav.stop()
            except Exception:
                pass
            self._active_wav = None
        if self._media_player is not None:
            try:
                self._media_player.stop()
            except Exception:
                pass

    def clear_cache(self) -> None:
        self.stop()
        if self._media_player is not None:
            try:
                self._media_player.setSource(QUrl())
            except Exception:
                self._logger.exception("Could not release action audio media")
        self.discard_wav_cache(self._wav_effects)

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
            if hasattr(player, "mediaStatusChanged"):
                player.mediaStatusChanged.connect(self._on_media_status_changed)
            self._media_player = player
            self._audio_output = output
        return self._media_player, self._audio_output

    def _on_media_status_changed(self, status: object) -> None:
        if QMediaPlayer is None:
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            if self._pending_media_play and self._enabled and self._media_player is not None:
                self._media_player.play()
        elif status in (QMediaPlayer.MediaStatus.BufferedMedia, QMediaPlayer.MediaStatus.EndOfMedia):
            self._pending_media_play = False

"""Global built-in and form-scoped background music player with shuffle, ducking, and custom imports."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
import logging
import os
from pathlib import Path
from random import Random

from PySide6.QtCore import QObject, QUrl, Signal

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer
except (ImportError, OSError):  # pragma: no cover
    QAudioOutput = QMediaDevices = QMediaPlayer = None

from .music_pack import (
    GLOBAL_MUSIC_FORM_ID,
    GLOBAL_MUSIC_PET_ID,
    FormMusicDefinition,
    MusicPackDefinition,
    MusicTrackDefinition,
    UserMusicLibrary,
)

_LOGGER = logging.getLogger(__name__)
BackendFactory = Callable[[QObject], tuple[QMediaPlayer, QAudioOutput] | None]

_GLOBAL_MUSIC_CONFIG = FormMusicDefinition(
    form_key="__global__",
    label="凡人音乐",
    tracks=(),
    autoplay=False,
    shuffle=True,
    volume=0.65,
    duck_volume=0.22,
    allow_custom_import=True,
    use_builtin_library=True,
    trigger_actions=(),
)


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


def _dedupe_tracks(tracks: Iterable[MusicTrackDefinition]) -> tuple[MusicTrackDefinition, ...]:
    seen: set[str] = set()
    ordered: list[MusicTrackDefinition] = []
    for track in tracks:
        key = track.id.casefold()
        if key not in seen:
            seen.add(key)
            ordered.append(track)
    return tuple(ordered)


class MusicController(QObject):
    """Manage app-wide built-in RMJI music and form-scoped repertoire (e.g., Songyu's Guzheng)."""

    stateChanged = Signal()
    formTrackFinished = Signal()

    def __init__(
        self,
        library: UserMusicLibrary,
        parent: QObject | None = None,
        *,
        builtin_tracks: Iterable[MusicTrackDefinition] = (),
        backend_factory: BackendFactory | None = None,
        rng: Random | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(parent)
        self._library = library
        self._builtin_tracks: tuple[MusicTrackDefinition, ...] = _dedupe_tracks(builtin_tracks)
        self._backend_factory = backend_factory
        self._rng = rng or Random()
        self._logger = logger or _LOGGER
        self._backend: tuple[QMediaPlayer, QAudioOutput] | None = None
        self._pet_id: str | None = None
        self._form_id: str | None = None
        self._form_config: FormMusicDefinition | None = None
        self._config: FormMusicDefinition | None = None
        self._tracks: tuple[MusicTrackDefinition, ...] = ()
        self._current: MusicTrackDefinition | None = None
        self._history: deque[str] = deque(maxlen=12)
        self._sound_enabled = True
        self._user_volume = 0.65
        self._paused = False
        self._ducked = False
        self._started_by_form = False
        self._form_music_mode = "action_audio"
        self._should_continue_after_form_track: Callable[[], bool] | None = None
        self._connected = False
        self._pending_play = False

    @property
    def active_config(self) -> FormMusicDefinition | None:
        return self._config

    @property
    def form_config(self) -> FormMusicDefinition | None:
        return self._form_config

    @property
    def has_form_music(self) -> bool:
        return self._form_config is not None

    @property
    def has_music(self) -> bool:
        return self._config is not None and (bool(self._tracks) or self._config.allow_custom_import)

    @property
    def allow_custom_import(self) -> bool:
        return self._config is not None and self._config.allow_custom_import

    @property
    def builtin_tracks(self) -> tuple[MusicTrackDefinition, ...]:
        return self._builtin_tracks

    @property
    def tracks(self) -> tuple[MusicTrackDefinition, ...]:
        return self._tracks

    @property
    def current_track(self) -> MusicTrackDefinition | None:
        return self._current

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def playing(self) -> bool:
        return self._config is not None and self._current is not None and not self._paused and self._sound_enabled

    @property
    def form_music_mode(self) -> str:
        return self._form_music_mode

    @property
    def holding_form_for_song(self) -> bool:
        """True while a form-triggered library track is actively playing and should finish before form exit."""
        return (
            self._form_music_mode == "music_library"
            and self._form_config is not None
            and self._started_by_form
            and self.playing
        )

    def set_form_track_continue_predicate(self, callback: Callable[[], bool] | None) -> None:
        self._should_continue_after_form_track = callback

    def configure(
        self,
        *,
        sound_enabled: bool,
        music_volume: float | None = None,
        form_music_mode: str | None = None,
    ) -> None:
        prev_enabled = self._sound_enabled
        prev_mode = self._form_music_mode
        self._sound_enabled = bool(sound_enabled)
        if music_volume is not None:
            self._user_volume = max(0.0, min(1.0, float(music_volume)))
        if form_music_mode is not None and form_music_mode in {"action_audio", "music_library"}:
            self._form_music_mode = form_music_mode
        if not self._sound_enabled:
            self._stop_backend()
        elif self._form_music_mode != prev_mode:
            if self._form_music_mode == "action_audio":
                if self._started_by_form:
                    self._stop_backend()
                    self._current = None
                    self._paused = False
                    self._started_by_form = False
            elif (
                self._form_music_mode == "music_library"
                and self._form_config is not None
                and self._form_config.autoplay
                and self._tracks
                and not self.playing
            ):
                self._started_by_form = True
                self._paused = False
                self._play_next_internal(shuffle=self._form_config.shuffle)
                return
        elif not prev_enabled and self._config is not None and not self._paused:
            if self._current is not None:
                self._start_track(self._current)
            elif (
                self._form_music_mode == "music_library"
                and self._form_config is not None
                and self._form_config.autoplay
                and self._tracks
            ):
                self._started_by_form = True
                self._play_next_internal(shuffle=self._form_config.shuffle)
                return
        else:
            self._apply_volume()
        self.stateChanged.emit()

    def set_ducked(self, ducked: bool) -> None:
        flag = bool(ducked)
        if self._ducked != flag:
            self._ducked = flag
            self._apply_volume()

    def set_builtin_tracks(self, tracks: Iterable[MusicTrackDefinition]) -> None:
        """Hot-reload modular official music pack tracks in place without restarting."""
        new_tracks = _dedupe_tracks(tracks)
        if new_tracks == self._builtin_tracks:
            return
        self._builtin_tracks = new_tracks
        if self._pet_id is not None and self._form_id is not None:
            config = self._effective_config(self._form_config)
            if config is None:
                self._config = None
                self._tracks = ()
                self._current = None
                self._paused = False
                self._started_by_form = False
                self._stop_backend()
            else:
                self._config = config
                merged = self._merge_tracks(self._pet_id, self._form_id, config, self._form_config)
                self._tracks = merged
                if self._current is not None and all(t.id != self._current.id for t in merged):
                    self._current = None
                    self._paused = False
                    self._started_by_form = False
                    self._stop_backend()
        self.stateChanged.emit()

    def _effective_config(self, form_config: FormMusicDefinition | None) -> FormMusicDefinition | None:
        if form_config is not None:
            return form_config
        if self._builtin_tracks or self._library.list_tracks(GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID):
            return _GLOBAL_MUSIC_CONFIG
        return None

    def sync_context(
        self, pet_id: str, form_id: str, music_pack: MusicPackDefinition | None
    ) -> None:
        form_config = music_pack.for_form(form_id) if music_pack is not None else None
        config = self._effective_config(form_config)
        same_slot = (self._pet_id, self._form_id) == (pet_id, form_id)
        if config is None:
            had = self._config is not None or self._current is not None
            self._pet_id, self._form_id = pet_id, form_id
            self._form_config, self._config = None, None
            self._tracks = ()
            self._current = None
            self._paused = False
            self._started_by_form = False
            self._stop_backend()
            if had:
                self.stateChanged.emit()
            return

        merged = self._merge_tracks(pet_id, form_id, config, form_config)
        if same_slot and self._config is not None:
            self._form_config = form_config
            self._config = config
            self._tracks = merged
            if self._current is not None and all(t.id != self._current.id for t in merged):
                self._current = None
                self._started_by_form = False
                self._stop_backend()
            self.stateChanged.emit()
            return

        was_exclusive_form = self._form_config is not None and not self._form_config.use_builtin_library
        matching_current = (
            next((t for t in merged if t.id == self._current.id), None)
            if self._current is not None
            else None
        )
        keep_playing = (
            not self._started_by_form
            and not was_exclusive_form
            and matching_current is not None
            and not self._paused
        )

        self._pet_id = pet_id
        self._form_id = form_id
        self._form_config = form_config
        self._config = config
        self._tracks = merged

        if keep_playing:
            self._current = matching_current
            self._apply_volume()
            self.stateChanged.emit()
            return

        self._stop_backend()
        self._current = None
        self._paused = False
        self._started_by_form = False
        if (
            self._form_music_mode == "music_library"
            and form_config is not None
            and form_config.autoplay
            and self._sound_enabled
            and self._tracks
        ):
            self._started_by_form = True
            self._play_next_internal(shuffle=form_config.shuffle)
        else:
            self.stateChanged.emit()

    def ensure_playing_for_action(self, action_key: str) -> bool:
        """Guarantee music playback for music-bound actions when music_library mode is selected."""
        if self._form_music_mode != "music_library":
            return False
        key = str(action_key)
        is_trigger = (
            (self._form_config is not None and key in self._form_config.trigger_actions)
            or key.startswith("guzheng")
        )
        if not is_trigger or not self._sound_enabled or self._config is None or not self._tracks:
            return False
        if self.playing:
            return True
        if self._current is None:
            self._started_by_form = True
        self._paused = False
        self._play_next_internal(shuffle=True)
        return True

    def _merge_tracks(
        self,
        pet_id: str,
        form_id: str,
        config: FormMusicDefinition,
        form_config: FormMusicDefinition | None,
    ) -> tuple[MusicTrackDefinition, ...]:
        tracks: list[MusicTrackDefinition] = list(config.tracks)
        if config.use_builtin_library:
            tracks.extend(self._builtin_tracks)
            if config.allow_custom_import:
                tracks.extend(self._library.list_tracks(GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID))
                if form_config is not None:
                    tracks.extend(self._library.list_tracks(pet_id, form_id))
        elif config.allow_custom_import:
            tracks.extend(self._library.list_tracks(pet_id, form_id))
        return _dedupe_tracks(tracks)

    def _storage_slot(self) -> tuple[str, str]:
        if self._config is not None and self._config.use_builtin_library:
            return GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID
        assert self._pet_id is not None and self._form_id is not None
        return self._pet_id, self._form_id

    def _pick_next(self, *, shuffle: bool) -> MusicTrackDefinition | None:
        if not self._tracks:
            return None
        if len(self._tracks) == 1:
            return self._tracks[0]
        if not shuffle:
            if self._current is None:
                return self._tracks[0]
            ids = [t.id for t in self._tracks]
            try:
                idx = (ids.index(self._current.id) + 1) % len(self._tracks)
            except ValueError:
                idx = 0
            return self._tracks[idx]
        recent = set(self._history)
        candidates = [t for t in self._tracks if t.id not in recent]
        if not candidates:
            current_id = self._current.id if self._current is not None else None
            candidates = [t for t in self._tracks if t.id != current_id] or list(self._tracks)
        return self._rng.choice(candidates)

    def _play_next_internal(self, *, shuffle: bool) -> MusicTrackDefinition | None:
        if self._config is None or not self._tracks:
            return None
        track = self._pick_next(shuffle=shuffle)
        if track is None:
            return None
        self._paused = False
        self._start_track(track)
        self.stateChanged.emit()
        return track

    def next_track(self, *, shuffle: bool | None = None) -> MusicTrackDefinition | None:
        if self._config is None or not self._tracks:
            return None
        if self._form_config is None or not self._form_config.autoplay:
            self._started_by_form = False
        use_shuffle = self._config.shuffle if shuffle is None else shuffle
        return self._play_next_internal(shuffle=use_shuffle)

    def play_track(self, track_id: str) -> bool:
        if self._config is None:
            return False
        track = next((t for t in self._tracks if t.id == track_id), None)
        if track is None:
            return False
        if self._form_config is None or not self._form_config.autoplay:
            self._started_by_form = False
        self._paused = False
        self._start_track(track)
        self.stateChanged.emit()
        return True

    def toggle_paused(self) -> bool:
        if self._config is None:
            return False
        if self._current is None:
            if self._tracks:
                self.next_track()
                return True
            return False
        self._paused = not self._paused
        if not self._paused and (self._form_config is None or not self._form_config.autoplay):
            self._started_by_form = False
        if self._backend is not None:
            player, _ = self._backend
            if self._paused:
                self._pending_play = False
                player.pause()
            elif self._sound_enabled:
                self._apply_volume()
                self._pending_play = True
                player.play()
        elif not self._paused and self._sound_enabled:
            self._start_track(self._current)
        self.stateChanged.emit()
        return True

    def import_tracks(self, source_paths: Iterable[Path]) -> list[MusicTrackDefinition]:
        if self._config is None:
            self._config = _GLOBAL_MUSIC_CONFIG
        elif not self._config.allow_custom_import:
            return []
        slot_pet, slot_form = self._storage_slot()
        imported = self._library.import_files(slot_pet, slot_form, source_paths)
        if imported:
            pet_id = self._pet_id or GLOBAL_MUSIC_PET_ID
            form_id = self._form_id or GLOBAL_MUSIC_FORM_ID
            self._tracks = self._merge_tracks(pet_id, form_id, self._config, self._form_config)
            if self._form_config is None or not self._form_config.autoplay:
                self._started_by_form = False
            self._paused = False
            self._start_track(imported[0])
            self.stateChanged.emit()
        return imported

    def remove_custom_track(self, track_id: str) -> bool:
        if self._config is None or self._pet_id is None or self._form_id is None:
            return False
        was_current = self._current is not None and self._current.id == track_id
        slot_pet, slot_form = self._storage_slot()
        removed = self._library.remove_track(slot_pet, slot_form, track_id)
        if not removed and (slot_pet, slot_form) != (self._pet_id, self._form_id):
            removed = self._library.remove_track(self._pet_id, self._form_id, track_id)
        if not removed:
            return False
        self._tracks = self._merge_tracks(self._pet_id, self._form_id, self._config, self._form_config)
        if was_current:
            self._current = None
            self._stop_backend()
            if self._tracks and not self._paused and self._sound_enabled:
                self._play_next_internal(shuffle=self._config.shuffle)
                return True
        self.stateChanged.emit()
        return True

    def release_pack_media(self, pack_dir: Path | None = None) -> None:
        """Stop only pack-local or form-auto-started playback when switching/reloading a pet."""
        if self._current is None:
            return
        in_pack = False
        if pack_dir is not None:
            try:
                in_pack = pack_dir.resolve() in self._current.file.resolve().parents
            except OSError:
                in_pack = True
        if self._started_by_form or in_pack:
            self.release_media()

    def release_media(self) -> None:
        self._stop_backend()
        self._current = None
        self._paused = False
        self._started_by_form = False

    def _ensure_backend(self) -> tuple[QMediaPlayer, QAudioOutput] | None:
        if self._backend is None:
            self._backend = (self._backend_factory or _create_backend)(self)
            if self._backend is not None and not self._connected:
                player, _ = self._backend
                if hasattr(player, "mediaStatusChanged"):
                    player.mediaStatusChanged.connect(self._on_media_status_changed)
                self._connected = True
        return self._backend

    def _effective_volume(self) -> float:
        base = self._config.volume if self._config is not None else 0.65
        vol = max(0.0, min(1.0, self._user_volume * base))
        if self._ducked and self._config is not None:
            vol *= self._config.duck_volume
        return max(0.0, min(1.0, vol))

    def _apply_volume(self) -> None:
        if self._backend is not None:
            self._backend[1].setVolume(self._effective_volume())

    def _start_track(self, track: MusicTrackDefinition) -> None:
        self._current = track
        if track.id not in self._history:
            self._history.append(track.id)
        if not self._sound_enabled:
            self._stop_backend()
            return
        backend = self._ensure_backend()
        if backend is None:
            return
        player, output = backend
        output.setVolume(self._effective_volume())
        self._pending_play = True
        player.stop()
        player.setSource(QUrl.fromLocalFile(str(track.file)))
        # Windows Media Foundation (windowsmediaplugin.dll in frozen builds) drops
        # play() called synchronously during LoadingMedia; _on_media_status_changed
        # re-issues play() when LoadedMedia arrives. Also call play() now for
        # backends (ffmpeg / test fakes) that accept immediate play().
        status = player.mediaStatus() if hasattr(player, "mediaStatus") else None
        if (
            QMediaPlayer is None
            or status is None
            or status != QMediaPlayer.MediaStatus.LoadingMedia
        ):
            player.play()

    def _stop_backend(self) -> None:
        self._pending_play = False
        if self._backend is not None:
            player, _ = self._backend
            player.stop()
            player.setSource(QUrl())

    def _on_media_status_changed(self, status: object) -> None:
        if QMediaPlayer is None:
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            if (
                self._pending_play
                and self._backend is not None
                and not self._paused
                and self._sound_enabled
            ):
                player, output = self._backend
                output.setVolume(self._effective_volume())
                player.play()
        elif status == QMediaPlayer.MediaStatus.BufferedMedia:
            self._pending_play = False
        elif status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._pending_play = False
            if (
                self._started_by_form
                and self._form_music_mode == "music_library"
                and self._form_config is not None
            ):
                should_continue = (
                    self._should_continue_after_form_track()
                    if self._should_continue_after_form_track is not None
                    else True
                )
                if not should_continue:
                    self._current = None
                    self._started_by_form = False
                    self._paused = False
                    self._stop_backend()
                    self.stateChanged.emit()
                    self.formTrackFinished.emit()
                    return
            if self._config is not None and not self._paused and self._sound_enabled and self._tracks:
                self._play_next_internal(shuffle=self._config.shuffle)

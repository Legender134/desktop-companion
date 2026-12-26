"""Global built-in and form-scoped background music player with shuffle, ducking, and custom imports."""

from __future__ import annotations

from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, replace
import logging
import os
from pathlib import Path
from random import Random
from threading import Thread

from PySide6.QtCore import QObject, Qt, QTimer, QUrl, Signal, Slot

try:
    from PySide6.QtMultimedia import QAudioOutput, QMediaDevices, QMediaPlayer
except (ImportError, OSError):  # pragma: no cover
    QAudioOutput = QMediaDevices = QMediaPlayer = None

from .audio_arbitration import MusicOwner
from .audio_player import _stop_and_clear_source, path_in_pack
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

_START_TIMEOUT_MS = 8_000


@dataclass(frozen=True, slots=True)
class _MusicContext:
    instance_id: str
    generation: int
    pet_id: str
    form_id: str
    form_config: FormMusicDefinition | None


@dataclass(slots=True)
class _FormRestore:
    owner: MusicOwner
    exit_requested: bool = False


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
    """Play one track for the whole desktop, with an optional form owner."""

    stateChanged = Signal()
    formTrackFinished = Signal(object, int)
    formTrackFailed = Signal(object, int)
    formOwnershipLost = Signal(object, int)
    importFinished = Signal(object, object)  # imported tracks, error or None
    _importReady = Signal(object, object)

    def __init__(
        self,
        library: UserMusicLibrary,
        parent: QObject | None = None,
        *,
        builtin_tracks: Iterable[MusicTrackDefinition] = (),
        import_context_is_current: Callable[[str, int, str], bool] | None = None,
        backend_factory: BackendFactory | None = None,
        rng: Random | None = None,
        logger: logging.Logger | None = None,
    ) -> None:
        super().__init__(parent)
        self._library = library
        self._import_context_is_current = import_context_is_current
        self._pending_import: tuple[_MusicContext | None, int] | None = None
        self._import_worker: Thread | None = None
        self._closed = False
        self._importReady.connect(self._finish_import, Qt.ConnectionType.QueuedConnection)
        self._form_was_playing = False
        self._custom_track_cache: dict[tuple[str, str], tuple[MusicTrackDefinition, ...]] = {}
        self._builtin_tracks = _dedupe_tracks(builtin_tracks)
        self._backend_factory = backend_factory
        self._rng = rng or Random()
        self._logger = logger or _LOGGER
        self._backend: tuple[QMediaPlayer, QAudioOutput] | None = None
        self._contexts: dict[str, _MusicContext] = {}
        self._context: _MusicContext | None = None
        self._config: FormMusicDefinition | None = None
        self._tracks: tuple[MusicTrackDefinition, ...] = ()
        self._current: MusicTrackDefinition | None = None
        self._owner: MusicOwner | None = None
        # A finished form can be waiting for a click while another pet uses the player.
        self._form_restores: dict[str, _FormRestore] = {}
        self._failed_owner: MusicOwner | None = None
        self._track_token = 0
        self._explicit_form_request = False
        self._history: deque[str] = deque(maxlen=12)
        self._sound_enabled = True
        self._user_volume = 0.65
        self._paused = False
        self._pause_token = 0
        self._ducked = False
        self._form_music_mode = "action_audio"
        self._should_continue_after_form_track: Callable[[MusicOwner], bool] | None = None
        self._connections: list[tuple[object, Callable]] = []
        self._backend_playing = False
        self._pending_play = False
        self._loaded_play_attempted = False
        self._backend_epoch = 0
        self._resume_position: int | None = None
        self._suspended_music: tuple[MusicOwner, int] | None = None
        self._path_blocked: Callable[[Path], bool] | None = None
        self._start_timer = QTimer(self)
        self._start_timer.setSingleShot(True)
        self._stopped_timer = QTimer(self)
        self._stopped_timer.setSingleShot(True)

    @property
    def active_config(self) -> FormMusicDefinition | None:
        return self._config

    @property
    def form_config(self) -> FormMusicDefinition | None:
        return self._context.form_config if self._context is not None else None

    @property
    def has_form_music(self) -> bool:
        return self.form_config is not None

    @property
    def has_music(self) -> bool:
        return self._config is not None and (bool(self._tracks) or self._config.allow_custom_import)

    def has_music_for(self, instance_id: str) -> bool:
        config = self.config_for(instance_id)
        return config is not None and (config.allow_custom_import or bool(self.tracks_for(instance_id)))

    def _control_context_allowed(self, context: _MusicContext) -> bool:
        owner = self._owner
        return (
            owner is None
            or (owner.instance_id, owner.generation) == (context.instance_id, context.generation)
            or (
                owner.instance_id is None
                and (context == self._context or (self.form_config is None and context.form_config is None))
            )
        )

    def config_for(self, instance_id: str) -> FormMusicDefinition | None:
        context = self._contexts.get(instance_id)
        if context is None or not self._control_context_allowed(context):
            return None
        if context == self._context:
            return self._config
        if context.form_config is not None:
            return context.form_config
        return _GLOBAL_MUSIC_CONFIG if self._global_tracks() else None

    def tracks_for(self, instance_id: str) -> tuple[MusicTrackDefinition, ...]:
        context = self._contexts.get(instance_id)
        if context is None or not self._control_context_allowed(context):
            return ()
        if context == self._context:
            return self._tracks
        if context.form_config is not None:
            return self._merge_tracks(context, context.form_config)
        return self._global_tracks()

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
    def owner(self) -> MusicOwner | None:
        return self._owner

    @property
    def paused(self) -> bool:
        return self._paused

    @property
    def paused_token(self) -> int | None:
        """Identify the pause that an explicit action can undo."""
        return self._pause_token if self._paused else None

    def action_resume_token(self, instance_id: str) -> int | None:
        """Only a new request can override an existing pause or pending song exit."""
        ended = self.pending_form_restore(instance_id)
        # Keep completed track IDs distinct from the positive pause tokens.
        return -ended.track_token if ended is not None and not self._paused else self.paused_token

    def pending_form_restore(self, instance_id: str) -> MusicOwner | None:
        restore = self._form_restores.get(instance_id)
        return restore.owner if restore is not None else None

    def mark_form_exit_requested(self, owner: MusicOwner) -> None:
        # Retire the notification, keeping the autoplay guard until the form
        # actually changes, a new song takes ownership or the instance leaves.
        restore = self._form_restores.get(owner.instance_id)
        if restore is not None and restore.owner == owner:
            restore.exit_requested = True

    @property
    def playing(self) -> bool:
        return self._backend_playing and not self._paused and self._sound_enabled

    @property
    def form_music_mode(self) -> str:
        return self._form_music_mode

    @property
    def holding_form_for_song(self) -> bool:
        """Compatibility view of the current form hold."""
        return self._owner is not None and self.holds_form(self._owner.instance_id)

    def holds_form(self, instance_id: str | None, generation: int | None = None) -> bool:
        owner = self._owner
        return (
            owner is not None and owner.kind == "form" and owner.instance_id == instance_id
            and (generation is None or owner.generation == generation)
            and self._form_music_mode == "music_library"
            and (self.playing or (self._suspended_music is not None and not self._paused and self._sound_enabled))
        )

    def replaces_action_audio(
        self, action_key: str, *, instance_id: str = "main", generation: int = 0,
    ) -> bool:
        context = self._contexts.get(instance_id)
        return (
            context is not None and context.generation == generation
            and self.holds_form(instance_id, generation)
            and self._is_music_action(action_key, context.form_config)
        )

    def set_form_track_continue_predicate(self, callback: Callable | None, *, owner_aware: bool = False) -> None:
        if callback is None or owner_aware:
            self._should_continue_after_form_track = callback
        else:
            self._should_continue_after_form_track = lambda _owner: callback()

    def is_finished_track(self, owner: MusicOwner, token: int) -> bool:
        restore = self._form_restores.get(owner.instance_id)
        return (
            restore is not None and not restore.exit_requested and restore.owner == owner
            and self._is_retired_track(owner, token)
        )

    def is_failed_track(self, owner: MusicOwner, token: int) -> bool:
        return self._owner is None and self._failed_owner == owner and self._is_retired_track(owner, token)

    def _is_retired_track(self, owner: MusicOwner, token: int) -> bool:
        context = self._contexts.get(owner.instance_id)
        return (
            owner.track_token == token and context is not None
            and context.generation == owner.generation and context.form_id == owner.form_id
        )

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
        if form_music_mode in {"action_audio", "music_library"}:
            self._form_music_mode = form_music_mode

        if self._form_music_mode == "action_audio" and self._owner is not None and self._owner.kind == "form":
            self.release_media()
        elif not self._sound_enabled:
            self._stop_backend()
        elif not prev_enabled and self._owner is not None and self._current is not None and not self._paused:
            if self._suspended_music is not None:
                self.resume_pack_media()
            else:
                self._start_track(self._current, self._owner)
        elif self._sound_enabled and self._owner is None and (
            not prev_enabled or self._form_music_mode != prev_mode
        ):
            for context in tuple(self._contexts.values()):
                if self._autoplay_form(context):
                    return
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
        self._set_context(self._context)
        if self._current is not None and self._current not in self._playback_tracks():
            self._retire_lost_owner()
            return
        self.stateChanged.emit()

    def _global_tracks(self) -> tuple[MusicTrackDefinition, ...]:
        return _dedupe_tracks((
            *self._builtin_tracks,
            *self._custom_tracks(GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID),
        ))

    def _custom_tracks(self, pet_id: str, form_id: str) -> tuple[MusicTrackDefinition, ...]:
        slot = (pet_id, form_id)
        if slot not in self._custom_track_cache:
            self._custom_track_cache[slot] = self._library.list_tracks(*slot)
        return self._custom_track_cache[slot]

    def _set_context(self, context: _MusicContext | None) -> None:
        self._context = context
        form_config = self.form_config
        if context is not None and form_config is not None:
            self._config = form_config
            self._tracks = self._merge_tracks(context, form_config)
        else:
            self._tracks = self._global_tracks()
            self._config = _GLOBAL_MUSIC_CONFIG if self._tracks else None

    def sync_context(
        self,
        pet_id: str,
        form_id: str,
        music_pack: MusicPackDefinition | None,
        *,
        instance_id: str = "main",
        generation: int = 0,
        fallback_form_music: bool = False,
    ) -> None:
        registration = self._register_context(
            pet_id, form_id, music_pack, instance_id, generation, fallback_form_music,
        )
        if registration is None:
            return
        context, previous = registration
        owner = self._owner
        if owner is not None and owner.instance_id is not None:
            if owner.instance_id != instance_id:
                return
            same_form = (
                (owner.generation, owner.form_id) == (generation, form_id)
                and previous is not None and previous.pet_id == pet_id
            )
            if not same_form:
                self.release_media()

        if (
            self._context is None or self._context.instance_id == instance_id
            or (self._owner is None and context.form_config is not None)
        ):
            self._set_context(context)
            if self._current is not None and self._current not in self._playback_tracks():
                self.release_media()

        if self._owner is None and self._autoplay_form(context):
            return
        self.stateChanged.emit()

    def register_context_silently(
        self, pet_id: str, form_id: str, music_pack: MusicPackDefinition | None, *,
        instance_id: str, generation: int,
    ) -> None:
        """Expose a restored form's library without changing current playback."""
        registration = self._register_context(pet_id, form_id, music_pack, instance_id, generation)
        if registration is None:
            return
        context, _ = registration
        if self._owner is None and (
            self._context is None or self._context.instance_id == instance_id or context.form_config is not None
        ):
            self._set_context(context)
        self.stateChanged.emit()

    def _register_context(
        self, pet_id: str, form_id: str, music_pack: MusicPackDefinition | None,
        instance_id: str, generation: int, fallback_form_music: bool = False,
    ) -> tuple[_MusicContext, _MusicContext | None] | None:
        previous = self._contexts.get(instance_id)
        if previous is not None and generation < previous.generation:
            return None
        form_config = music_pack.for_form(form_id) if music_pack is not None else None
        if form_config is None and (fallback_form_music or (pet_id, form_id) == ("songyu", "guzheng")):
            form_config = replace(
                _GLOBAL_MUSIC_CONFIG, form_key=form_id, label="抚琴曲库", autoplay=True,
                trigger_actions=("guzhengPlay",),
            )
        context = _MusicContext(instance_id, generation, pet_id, form_id, form_config)
        if context == previous:
            return None
        self._form_restores.pop(instance_id, None)
        # Entry order decides which already-present form can autoplay when music is enabled.
        self._contexts.pop(instance_id, None)
        self._contexts[instance_id] = context
        return context, previous

    def _autoplay_form(self, context: _MusicContext) -> bool:
        config = context.form_config
        if (
            self._owner is not None or context.instance_id in self._form_restores or not self._sound_enabled
            or self._form_music_mode != "music_library" or config is None or not config.autoplay
        ):
            return False
        tracks = self._merge_tracks(context, config)
        if not tracks:
            return False
        self._set_context(context)
        self._explicit_form_request = False
        return self._play_next_internal(
            tracks, shuffle=config.shuffle, owner=self._form_owner(context),
        ) is not None

    @staticmethod
    def _form_owner(context: _MusicContext) -> MusicOwner:
        return MusicOwner("form", context.instance_id, context.generation, context.form_id, 0)

    @staticmethod
    def _is_music_action(action_key: str, config: FormMusicDefinition | None) -> bool:
        key = str(action_key)
        if config is not None and key in config.trigger_actions:
            return True
        return key.startswith("guzheng") and key not in {"guzhengIdle", "guzhengMoveLeft", "guzhengMoveRight"}

    def ensure_playing_for_action(
        self, action_key: str, *, instance_id: str = "main", generation: int = 0, explicit: bool = False,
        music_resume_token: int | None = None,
    ) -> bool:
        """Offer a musical action the player before its dedicated audio starts."""
        context = self._contexts.get(instance_id)
        if (
            context is None or context.generation != generation or not self._sound_enabled
            or self._form_music_mode != "music_library"
            or not self._is_music_action(action_key, context.form_config)
        ):
            return False
        # Resident continuations can inherit audio priority, but never permission
        # to start a new song after the previous one ended.
        resume = self.action_resume_token(instance_id)
        if resume is not None and music_resume_token != resume:
            return False
        owner = self._owner
        if owner is not None:
            if owner.kind == "manual":
                return False
            if owner.instance_id == instance_id:
                self._explicit_form_request |= explicit
                if not self._paused:
                    return self.playing
            elif not explicit or self._explicit_form_request:
                return False

        config = context.form_config or _GLOBAL_MUSIC_CONFIG
        tracks = self._merge_tracks(context, config)
        if not tracks:
            return False
        self._set_context(context)
        self._explicit_form_request = explicit
        self._play_next_internal(tracks, shuffle=True, owner=self._form_owner(context))
        return self.playing

    def _merge_tracks(
        self, context: _MusicContext, config: FormMusicDefinition,
    ) -> tuple[MusicTrackDefinition, ...]:
        tracks = list(config.tracks)
        if config.use_builtin_library:
            tracks.extend(self._builtin_tracks)
            if config.allow_custom_import:
                tracks.extend(self._custom_tracks(GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID))
        if config.allow_custom_import and context.form_config is not None:
            tracks.extend(self._custom_tracks(context.pet_id, context.form_id))
        return _dedupe_tracks(tracks)

    def _storage_slot(self, context: _MusicContext | None) -> tuple[str, str]:
        config = context.form_config if context is not None else None
        if context is None or config is None or config.use_builtin_library:
            return GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID
        return context.pet_id, context.form_id

    def _playback_tracks(self) -> tuple[MusicTrackDefinition, ...]:
        if self._owner is not None and self._owner.instance_id is None:
            return self._global_tracks()
        return self._tracks

    def _playback_config(self) -> FormMusicDefinition | None:
        if self._owner is not None and self._owner.instance_id is None:
            return _GLOBAL_MUSIC_CONFIG
        return self._config

    def _pick_next(
        self, tracks: tuple[MusicTrackDefinition, ...], *, shuffle: bool,
    ) -> MusicTrackDefinition | None:
        if not tracks:
            return None
        if len(tracks) == 1:
            return tracks[0]
        if not shuffle:
            if self._current is None:
                return tracks[0]
            ids = [t.id for t in tracks]
            try:
                idx = (ids.index(self._current.id) + 1) % len(tracks)
            except ValueError:
                idx = 0
            return tracks[idx]
        recent = set(self._history)
        candidates = [t for t in tracks if t.id not in recent]
        if not candidates:
            current_id = self._current.id if self._current is not None else None
            candidates = [t for t in tracks if t.id != current_id] or list(tracks)
        return self._rng.choice(candidates)

    def _play_next_internal(
        self,
        tracks: tuple[MusicTrackDefinition, ...],
        *,
        shuffle: bool,
        owner: MusicOwner | None,
    ) -> MusicTrackDefinition | None:
        track = self._pick_next(tracks, shuffle=shuffle)
        if track is None:
            return None
        started = self._start_track(track, owner or self._manual_owner(track))
        self.stateChanged.emit()
        return track if started else None

    def _manual_owner(self, track: MusicTrackDefinition) -> MusicOwner:
        context = self._context
        if context is None or track in self._global_tracks():
            return MusicOwner("manual", None, None, None, 0)
        return MusicOwner("manual", context.instance_id, context.generation, context.form_id, 0)

    def _command_allowed(self, instance_id: str | None, generation: int | None) -> bool:
        if instance_id is None:
            return True
        context = self._contexts.get(instance_id)
        return (
            context is not None and (generation is None or context.generation == generation)
            and self._control_context_allowed(context)
        )

    def can_import_for(self, instance_id: str | None = None, generation: int | None = None) -> bool:
        if self._closed:
            return False
        context = self._context if instance_id is None else self._contexts.get(instance_id)
        if instance_id is not None and (
            context is None or generation is not None and generation != context.generation
        ):
            return False
        config = context.form_config if context is not None else None
        owner = self._owner
        if owner is not None:
            if owner.instance_id is None:
                if self._storage_slot(context) != (GLOBAL_MUSIC_PET_ID, GLOBAL_MUSIC_FORM_ID):
                    return False
            elif context is None or (owner.instance_id, owner.generation) != (
                context.instance_id, context.generation,
            ):
                return False
        return config is None or config.allow_custom_import

    def _use_command_context(self, instance_id: str | None) -> None:
        if instance_id is not None:
            self._set_context(self._contexts[instance_id])

    def next_track(
        self, *, shuffle: bool | None = None, instance_id: str | None = None, generation: int | None = None,
    ) -> MusicTrackDefinition | None:
        if not self._command_allowed(instance_id, generation):
            return None
        self._use_command_context(instance_id)
        config = self._playback_config()
        if config is None:
            return None
        return self._play_next_internal(
            self._playback_tracks(), shuffle=config.shuffle if shuffle is None else shuffle, owner=None,
        )

    def play_track(
        self, track_id: str, *, instance_id: str | None = None, generation: int | None = None,
    ) -> bool:
        if not self._command_allowed(instance_id, generation):
            return False
        self._use_command_context(instance_id)
        tracks = _dedupe_tracks((*self._tracks, *self._global_tracks()))
        track = next((t for t in tracks if t.id == track_id), None)
        if track is None:
            return False
        started = self._start_track(track, self._manual_owner(track))
        self.stateChanged.emit()
        return started

    def toggle_paused(self, *, instance_id: str | None = None, generation: int | None = None) -> bool:
        if not self._command_allowed(instance_id, generation):
            return False
        self._use_command_context(instance_id)
        track, owner = self._current, self._owner
        if track is None or owner is None:
            return self.next_track(instance_id=instance_id, generation=generation) is not None
        self._paused = not self._paused
        if self._paused:
            self._pause_token += 1
        resume = not self._paused and self._sound_enabled
        if self._suspended_music is not None:
            if resume:
                self.resume_pack_media()
            self.stateChanged.emit()
            return True
        backend = self._backend
        if backend is not None and self._sound_enabled and (
            self._paused or self._source_matches(backend[0], track)
        ):
            self._detach_backend_events()
            owner = self._renew_owner(owner)
            player = backend[0]
            if self._paused:
                player.pause()
            elif resume:
                self._watch_backend(player, owner)
                self._request_backend_play(player, owner)
        elif resume:
            self._start_track(track, owner)
        self.stateChanged.emit()
        return True

    def import_tracks(
        self, source_paths: Iterable[Path], *, instance_id: str | None = None, generation: int | None = None,
    ) -> list[MusicTrackDefinition]:
        if not self.can_import_for(instance_id, generation):
            return []
        self._use_command_context(instance_id)
        slot = self._storage_slot(self._context)
        imported = self._library.import_files(*slot, source_paths)
        if imported:
            self._custom_track_cache.pop(slot, None)
            self._set_context(self._context)
            self._start_track(imported[0], self._manual_owner(imported[0]))
            self.stateChanged.emit()
        return imported

    def import_tracks_async(
        self, source_paths: Iterable[Path], *, instance_id: str | None = None, generation: int | None = None,
    ) -> bool:
        """Accept one batch at a time. importFinished runs on the controller thread."""
        if self._pending_import is not None or not self.can_import_for(instance_id, generation):
            return False
        paths = tuple(source_paths)
        self._use_command_context(instance_id)
        context = self._context
        slot = self._storage_slot(context)
        self._pending_import = (context, self._backend_epoch)
        library = self._library

        def run() -> None:
            try:
                result = library.import_files(*slot, paths), None
            except Exception as error:
                result = [], error
            try:
                self._importReady.emit(*result)
            except RuntimeError:
                pass  # Qt owner already destroyed.

        try:
            self._import_worker = Thread(target=run, daemon=True, name="DesktopCompanionMusicImport")
            self._import_worker.start()
        except RuntimeError:
            self._import_worker = None
            self._pending_import = None
            return False
        return True

    @Slot(object, object)
    def _finish_import(self, imported: list[MusicTrackDefinition], error: Exception | None) -> None:
        if self._pending_import is None:
            return
        context, epoch = self._pending_import
        self._pending_import = None
        self._import_worker = None
        if imported:
            slot = self._storage_slot(context)
            self._custom_track_cache.pop(slot, None)
            current = self._context is None if context is None else (
                self._contexts.get(context.instance_id) is context and self._context is context
            )
            if current and context is not None and self._import_context_is_current is not None:
                current = self._import_context_is_current(context.instance_id, context.generation, context.form_id)
            self._set_context(self._context)
            if current and epoch == self._backend_epoch and self.can_import_for():
                # A duplicate may have been removed after publication but
                # before this queued completion reached the controller.
                track = next((t for t in self._custom_tracks(*slot) if t.id == imported[0].id), None)
                if track is not None:
                    self._start_track(track, self._manual_owner(track))
            self.stateChanged.emit()
        self.importFinished.emit(imported, error)

    def remove_custom_track(
        self, track_id: str, *, instance_id: str | None = None, generation: int | None = None,
    ) -> bool:
        if not self._command_allowed(instance_id, generation):
            return False
        self._use_command_context(instance_id)
        context = self._context
        slot = self._storage_slot(context)
        removed = self._library.remove_track(*slot, track_id)
        if not removed and context is not None and slot != (context.pet_id, context.form_id):
            slot = (context.pet_id, context.form_id)
            removed = self._library.remove_track(*slot, track_id)
        if not removed:
            return False
        self._custom_track_cache.pop(slot, None)
        self._set_context(context)
        if self._current is not None and self._current.id == track_id:
            tracks = self._playback_tracks()
            config = self._playback_config()
            owner = self._owner
            continue_playing = not self._paused and self._sound_enabled
            self.release_media()
            if continue_playing and tracks and config is not None:
                self._play_next_internal(tracks, shuffle=config.shuffle, owner=owner)
                return True
        self.stateChanged.emit()
        return True

    def release_instance(self, instance_id: str, generation: int | None = None) -> None:
        context = self._contexts.get(instance_id)
        if context is None or (generation is not None and context.generation != generation):
            return
        del self._contexts[instance_id]
        self._form_restores.pop(instance_id, None)
        if self._owner is not None and self._owner.instance_id == instance_id:
            self.release_media()
        if self._context is context:
            self._set_context(next(iter(self._contexts.values()), None))
            self.stateChanged.emit()

    def release_pack_media(
        self, pack_dir: Path | None = None, *, instance_id: str | None = None, generation: int | None = None,
    ) -> None:
        """Release the track if it reads the affected directory or belongs to the given form."""
        if not self._command_allowed(instance_id, generation) or self._current is None:
            return
        if pack_dir is not None:
            try:
                if pack_dir.resolve() not in self._current.file.resolve().parents:
                    return
            except OSError:
                pass
        elif self._owner is None or self._owner.kind != "form":
            return
        self.release_media()
        self.stateChanged.emit()

    def suspend_pack_media(self, directory: Path, path_blocked: Callable[[Path], bool]) -> None:
        """Detach only the affected source and keep the selected track and owner."""
        self._path_blocked = path_blocked
        track, owner, backend = self._current, self._owner, self._backend
        if backend is None:
            return
        player = backend[0]
        if hasattr(player, "source"):
            source = player.source()
        elif track is not None and self._suspended_music is None:
            source = QUrl.fromLocalFile(str(track.file))
        else:
            return
        if not source.isLocalFile() or not path_in_pack(Path(source.toLocalFile()), directory):
            return
        if owner is not None and track is not None and self._suspended_music is None:
            # A second handoff can arrive before the reopened source loads.
            position = self._resume_position
            if position is None:
                position = player.position() if hasattr(player, "position") else 0
            self._suspended_music = (owner, position)
        try:
            self._stop_backend(strict=True)
        finally:
            self.stateChanged.emit()

    def resume_pack_media(self) -> None:
        track, owner, suspended = self._current, self._owner, self._suspended_music
        epoch = self._backend_epoch
        if (
            track is None or owner is None or suspended is None or suspended[0] != owner or self._paused
            or not self._sound_enabled or (self._path_blocked is not None and self._path_blocked(track.file))
        ):
            return
        if not self._same_playback(owner, epoch) or self._suspended_music is not suspended:
            return
        try:
            available = track.file.is_file()
        except OSError:
            self._logger.exception("Could not reopen music track %s", track.id)
            available = False
        self._suspended_music = None
        if available:
            self._open_track(track, owner, resume_position=suspended[1])
        else:
            self._retire_lost_owner()
            return
        self.stateChanged.emit()

    def close(self, *, timeout: float = 1.0) -> bool:
        """Let the single import finish its file/index transaction without pumping Qt."""
        if not self._closed:
            self._pending_import = None
            self.release_media()
            self._closed = True
        if self._import_worker is not None:
            self._import_worker.join(timeout=timeout)
            if self._import_worker.is_alive():
                return False
            self._import_worker = None
        return True

    def release_media(self) -> None:
        self._suspended_music = None
        self._form_was_playing = False
        self._owner = None
        self._failed_owner = None
        self._current = None
        self._paused = False
        self._explicit_form_request = False
        self._stop_backend()

    def _effective_volume(self) -> float:
        config = self._playback_config()
        base = config.volume if config is not None else 0.65
        volume = self._user_volume * base
        if self._ducked and config is not None:
            volume *= config.duck_volume
        return max(0.0, min(1.0, volume))

    def _apply_volume(self) -> None:
        if self._backend is not None:
            self._backend[1].setVolume(self._effective_volume())

    def _renew_owner(self, owner: MusicOwner) -> MusicOwner:
        if owner != self._owner:
            self._form_was_playing = False
        self._track_token += 1
        self._owner = replace(owner, track_token=self._track_token)
        if owner.instance_id is not None:
            self._form_restores.pop(owner.instance_id, None)
        elif self._context is not None:
            self._form_restores.pop(self._context.instance_id, None)
        self._failed_owner = None
        return self._owner

    @staticmethod
    def _source_matches(player: QMediaPlayer, track: MusicTrackDefinition) -> bool:
        return (
            QMediaPlayer is None or not isinstance(player, QMediaPlayer)
            or player.source() == QUrl.fromLocalFile(str(track.file))
        )

    def _same_playback(self, owner: MusicOwner | None, epoch: int) -> bool:
        return self._owner is owner and self._backend_epoch == epoch

    def _event_player(self, owner: MusicOwner, *, check_source: bool = True) -> QMediaPlayer | None:
        if (
            self._owner != owner or self._current is None or self._backend is None
            or self._paused or not self._sound_enabled or self._suspended_music is not None
        ):
            return None
        player = self._backend[0]
        return player if not check_source or self._source_matches(player, self._current) else None

    def _connect(self, signal, slot: Callable) -> None:
        if signal is not None:
            signal.connect(slot)
            self._connections.append((signal, slot))

    def _watch_backend(self, player: QMediaPlayer, owner: MusicOwner) -> None:
        epoch = self._backend_epoch

        def current(callback: Callable) -> Callable:
            def deliver(*args) -> None:
                if self._backend_epoch == epoch:
                    callback(*args)
            return deliver

        self._connect(getattr(player, "mediaStatusChanged", None), current(lambda status: self._on_media_status_changed(status, owner)))
        self._connect(getattr(player, "playbackStateChanged", None), current(lambda state: self._on_playback_state(state, owner)))
        self._connect(getattr(player, "errorOccurred", None), current(lambda _err, _msg: self._playback_failed(owner)))
        self._connect(self._start_timer.timeout, current(lambda: self._start_timed_out(owner)))
        self._connect(self._stopped_timer.timeout, current(lambda: self._confirm_backend_stopped(owner)))
        self._pending_play = True
        self._loaded_play_attempted = False
        self._start_timer.start(_START_TIMEOUT_MS)

    def _start_track(self, track: MusicTrackDefinition, owner: MusicOwner) -> bool:
        previous, previous_epoch = self._owner, self._backend_epoch
        if self._path_blocked is not None and self._path_blocked(track.file):
            return False
        if not self._same_playback(previous, previous_epoch):
            return False
        self._paused = False
        if owner.kind == "manual":
            self._explicit_form_request = False
        owner = self._renew_owner(owner)
        self._suspended_music = None
        epoch = self._backend_epoch + 1
        self._stop_backend()
        if not self._same_playback(owner, epoch):
            return False
        self._current = track
        return self._open_track(track, owner)

    def _open_track(self, track: MusicTrackDefinition, owner: MusicOwner, *, resume_position: int | None = None) -> bool:
        if not self._sound_enabled:
            return True
        epoch = self._backend_epoch
        self._resume_position = resume_position
        try:
            if self._backend is None:
                backend = (self._backend_factory or _create_backend)(self)
                if not self._same_playback(owner, epoch):
                    return False
                self._backend = backend
            if self._backend is None:
                self._playback_failed(owner)
                return False
            player = self._backend[0]
            self._apply_volume()
            if not self._same_playback(owner, epoch):
                return False
            player.setSource(QUrl.fromLocalFile(str(track.file)))
            if not self._same_playback(owner, epoch):
                return False
            self._watch_backend(player, owner)
            status = player.mediaStatus() if hasattr(player, "mediaStatus") else None
            if QMediaPlayer is not None and status == QMediaPlayer.MediaStatus.InvalidMedia:
                self._playback_failed(owner)
            elif QMediaPlayer is None or status != QMediaPlayer.MediaStatus.LoadingMedia:
                self._loaded_play_attempted = QMediaPlayer is not None and status == QMediaPlayer.MediaStatus.LoadedMedia
                self._request_backend_play(player, owner)
        except Exception:
            self._logger.exception("Could not start music track %s", track.id)
            if self._same_playback(owner, epoch):
                self._playback_failed(owner)
        if self._same_playback(owner, epoch) and track.id not in self._history:
            self._history.append(track.id)
        return self._same_playback(owner, epoch)

    def _request_backend_play(self, player: QMediaPlayer, owner: MusicOwner) -> None:
        if not self._pending_play:
            return
        epoch = self._backend_epoch
        self._pending_play = False
        try:
            self._apply_volume()
            if not self._same_playback(owner, epoch):
                return
            position, self._resume_position = self._resume_position, None
            if position and hasattr(player, "setPosition"):
                player.setPosition(position)
            if not self._same_playback(owner, epoch):
                return
            player.play()
        except Exception:
            self._logger.exception("Could not begin music playback")
            if self._same_playback(owner, epoch):
                self._playback_failed(owner)
            return
        if self._same_playback(owner, epoch) and not hasattr(player, "playbackStateChanged"):
            self._mark_backend_playing()

    def _mark_backend_playing(self) -> None:
        if not self._backend_playing:
            self._backend_playing = True
            self._form_was_playing = self._owner is not None and self._owner.kind == "form"
            self._start_timer.stop()
            self.stateChanged.emit()

    def _detach_backend_events(self) -> None:
        self._backend_epoch += 1
        self._resume_position = None
        self._pending_play = False
        self._backend_playing = False
        self._start_timer.stop()
        self._stopped_timer.stop()
        connections, self._connections = self._connections, []
        for signal, slot in connections:
            disconnect = getattr(signal, "disconnect", None)
            if disconnect is not None:
                try:
                    disconnect(slot)
                except (RuntimeError, TypeError):
                    self._logger.debug("Music signal was already disconnected", exc_info=True)

    def _stop_backend(self, *, strict: bool = False) -> None:
        self._detach_backend_events()
        if self._backend is not None:
            player = self._backend[0]
            try:
                _stop_and_clear_source(player)
            except (RuntimeError, OSError):
                if strict:
                    raise
                self._logger.exception("Could not release music media")

    def _on_playback_state(self, state: object, owner: MusicOwner) -> None:
        if QMediaPlayer is None:
            return
        stopped = state == QMediaPlayer.PlaybackState.StoppedState
        player = self._event_player(owner, check_source=not stopped)
        if player is None or getattr(player, "playbackState", lambda: state)() != state:
            return
        if state == QMediaPlayer.PlaybackState.PlayingState:
            self._stopped_timer.stop()
            self._mark_backend_playing()
        elif stopped and self._backend_playing:
            # The backend can publish Stopped before the corresponding EndOfMedia.
            self._stopped_timer.start(0)

    def _confirm_backend_stopped(self, owner: MusicOwner) -> None:
        player = self._event_player(owner, check_source=False)
        if player is None or not self._backend_playing or QMediaPlayer is None:
            return
        stopped = QMediaPlayer.PlaybackState.StoppedState
        if getattr(player, "playbackState", lambda: stopped)() != stopped:
            return
        status = getattr(player, "mediaStatus", lambda: None)()
        if status == QMediaPlayer.MediaStatus.EndOfMedia:
            self._on_track_finished(owner)
        else:
            self._playback_failed(owner)

    def _start_timed_out(self, owner: MusicOwner) -> None:
        if not self._backend_playing:
            self._playback_failed(owner)

    def _playback_failed(self, owner: MusicOwner) -> None:
        if self._owner != owner or self._paused or not self._sound_enabled:
            return
        self._retire_lost_owner()

    def _retire_lost_owner(self) -> None:
        # Suspension and opening the next track both clear backend_playing.
        owner = self._owner
        notify_form = owner is not None and owner.kind == "form" and self._form_was_playing
        self.release_media()
        if notify_form:
            self._failed_owner = owner
        self.stateChanged.emit()
        if notify_form and self.is_failed_track(owner, owner.track_token):
            self.formOwnershipLost.emit(owner, owner.track_token)
            if self.is_failed_track(owner, owner.track_token):
                self.formTrackFailed.emit(owner, owner.track_token)

    def _on_media_status_changed(self, status: object, owner: MusicOwner | None = None) -> None:
        if QMediaPlayer is None:
            return
        event_owner = owner or self._owner
        if event_owner is None:
            return
        player = self._event_player(event_owner)
        if player is None:
            return
        if owner is not None and isinstance(player, QMediaPlayer) and player.mediaStatus() != status:
            return
        if status == QMediaPlayer.MediaStatus.LoadedMedia:
            if not self._backend_playing and not self._loaded_play_attempted:
                # Windows Media Foundation can ignore an early play() request.
                self._loaded_play_attempted = True
                self._pending_play = True
                self._request_backend_play(player, event_owner)
        elif status == QMediaPlayer.MediaStatus.InvalidMedia:
            self._playback_failed(event_owner)
        elif status == QMediaPlayer.MediaStatus.EndOfMedia and self.playing:
            self._on_track_finished(event_owner)

    def _on_track_finished(self, owner: MusicOwner) -> None:
        if self._owner != owner:
            return
        epoch = self._backend_epoch
        if (
            owner.kind == "form" and self._should_continue_after_form_track is not None
            and not self._should_continue_after_form_track(owner)
        ):
            if not self._same_playback(owner, epoch):
                return
            self.release_media()
            assert owner.instance_id is not None
            self._form_restores[owner.instance_id] = _FormRestore(owner)
            self.stateChanged.emit()
            if self.is_finished_track(owner, owner.track_token):
                self.formTrackFinished.emit(owner, owner.track_token)
            return
        config = self._playback_config()
        tracks = self._playback_tracks()
        if not self._same_playback(owner, epoch):
            return
        if config is not None and tracks:
            started = self._play_next_internal(tracks, shuffle=config.shuffle, owner=owner)
            if started is None and self._same_playback(owner, epoch):
                self._playback_failed(owner)
        else:
            self._retire_lost_owner()

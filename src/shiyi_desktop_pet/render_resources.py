"""Process-wide render budgets and revision-scoped readers for desktop pets."""

from __future__ import annotations

from collections import OrderedDict
from collections.abc import Callable, Iterable, Iterator
from concurrent.futures import Future
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import logging
from pathlib import Path
import stat
from threading import Condition, Event, RLock, Thread
from time import monotonic
from typing import TYPE_CHECKING, NamedTuple
from weakref import ReferenceType, finalize, ref

from PySide6.QtCore import QByteArray
from PySide6.QtGui import QImage

from .async_preloader import (
    _STRIP_WORKER_COUNT,
    DecodeBudgetBusy,
    PreloadCancelled,
    SurfaceCache,
    _discard_pixels,
    _surface_budget_bytes,
    _system_memory_bytes,
    defer_image_disposal,
)

if TYPE_CHECKING:
    from .animation_catalog import AnimationCatalog
    from .models import PetDefinition
    from .pet_registry import PetRegistrySnapshot

_LOG = logging.getLogger(__name__)


class DecodeBudgetExceeded(ValueError):
    """An atlas or composition cannot fit in the configured render budget."""


class DirectoryReadUnavailable(ValueError):
    """A pack change has closed or revoked admission for a read."""


def is_render_budget_error(error: BaseException) -> bool:
    """Identify capacity denials wrapped by atlas or catalog loading."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (DecodeBudgetExceeded, DecodeBudgetBusy)):
            return True
        cause = cause.__cause__
    return False


type _FileStamp = tuple[Path] | tuple[Path, int, int, int]


def _file_stamp(path: Path) -> _FileStamp:
    try:
        stat = path.stat()
        return path, stat.st_size, stat.st_mtime_ns, stat.st_ctime_ns
    except OSError:
        return (path,)


def _asset_stamp(path: Path, directories: dict[Path, Path]) -> _FileStamp:
    """Resolve each pack directory once per scan, including separate add-on roots."""
    parent = path.parent
    directory = directories.get(parent)
    if directory is None:
        directory = directories[parent] = parent.resolve()
    # A revision keeps every stamp alive. Reuse already canonical manifest
    # paths, including their original case, instead of duplicating thousands.
    candidate = path if str(parent) == str(directory) else directory / path.name
    try:
        info = candidate.stat(follow_symlinks=False)
    except OSError:
        return _file_stamp(path.resolve())
    # Ordinary atlas files are bare names. Preserve full resolution for
    # links, Windows reparse points and any non-regular entry.
    if (not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT):
        return _file_stamp(path.resolve())
    return candidate, info.st_size, info.st_mtime_ns, info.st_ctime_ns


@dataclass(frozen=True)
class PackRevision:
    # The fingerprint includes the source and asset paths. Retain paths in
    # equality, but don't rehash every directory on every surface lookup.
    source: Path = field(hash=False)
    tier: str
    overlay_fingerprint: str
    reload_epoch: int
    asset_directories: tuple[Path, ...] = field(default=(), hash=False)
    pet_id: str = ""
    # Retained on the scan snapshot only. Bound runtime/cache keys use the digest.
    file_stamps: tuple[_FileStamp, ...] = field(default=(), compare=False, repr=False)

    @property
    def source_root(self) -> Path:
        return self.source.parent

    @classmethod
    def from_definition(cls, definition: PetDefinition, reload_epoch: int = 0) -> PackRevision:
        source = definition.manifest_path.resolve()
        paths = set()
        for atlas in definition.atlases:
            paths.add(atlas.path)
            paths.update(atlas.row_strips)
            if atlas.video is not None:
                paths.add(atlas.video.path)
                if atlas.video.hitmask_path is not None:
                    paths.add(atlas.video.hitmask_path)
        resolved: dict[Path, Path] = {}
        sources = {_file_stamp(source)}
        sources.update(_asset_stamp(path, resolved) for path in paths)
        stamps = tuple(sorted(sources))
        fingerprint = hashlib.sha256(repr((definition, stamps)).encode("utf-8")).hexdigest()
        directories = tuple(sorted({stamp[0].parent for stamp in stamps}))
        return cls(source, definition.pack_tier, fingerprint, reload_epoch, directories, definition.pet_id, stamps)

    def sources_match(self) -> bool:
        """Check a previously scanned candidate before reusing its cached decoded pixels."""
        return all(_file_stamp(stamp[0]) == stamp for stamp in self.file_stamps)


@dataclass(frozen=True)
class RenderCapacity:
    accepted: bool
    soft_limit: int
    hard_limit: int
    reason: str | None = None


class _DecodeLane:
    """Run one queued callback per owner, promoting work that has waited."""

    def __init__(self, name: str, workers: int) -> None:
        self._name = name
        self._worker_limit = workers
        self._workers: list[Thread] = []
        self._condition = Condition()
        self._queued: OrderedDict[object, tuple[int, float, Callable[[], None]]] = OrderedDict()
        self._active_count = 0
        self._closed = False

    def schedule(self, owner: object, priority: int, work: Callable[[], None]) -> None:
        with self._condition:
            if self._closed:
                raise PreloadCancelled("Shared decode lane closed")
            previous = self._queued.get(owner)
            queued_at = previous[1] if previous is not None else monotonic()
            self._queued[owner] = priority, queued_at, work
            needed = min(self._worker_limit, self._active_count + len(self._queued))
            try:
                while len(self._workers) < needed:
                    worker = Thread(target=self._run, daemon=True, name=self._name)
                    worker.start()
                    self._workers.append(worker)
            except BaseException:
                if previous is None:
                    del self._queued[owner]
                else:
                    self._queued[owner] = previous
                raise
            finally:
                self._condition.notify_all()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: self._closed or self._queued)
                if self._closed and not self._queued:
                    return
                now = monotonic()
                owner = min(self._queued, key=lambda key: (
                    max(0, self._queued[key][0] - int(now - self._queued[key][1])),
                    self._queued[key][1],
                ))
                _, _, work = self._queued.pop(owner)
                self._active_count += 1
            try:
                work()
            except Exception:
                _LOG.exception("Shared atlas worker failed")
            finally:
                with self._condition:
                    self._active_count -= 1
            del work, owner

    def shutdown(self, *, drain: bool = False) -> None:
        with self._condition:
            self._closed = True
            if not drain:
                self._queued.clear()
            self._condition.notify_all()

    def wait_for_workers(self, deadline: float | None = None) -> bool:
        with self._condition:
            workers = tuple(self._workers)
        for worker in workers:
            worker.join(None if deadline is None else max(0.0, deadline - monotonic()))
        return all(not worker.is_alive() for worker in workers)


class ScopedSurfaceCache:
    """View a shared cache through one owner token and one revision."""

    def __init__(self, resources: SharedRenderResources, revision: PackRevision) -> None:
        self._resources = resources
        self._cache = resources.surface_cache
        self._revision = revision
        self._owner = object()
        self._retire = finalize(self, self._cache.retire_owner, self._owner)
        self._lock = RLock()
        self._spent_actions: frozenset[object] = frozenset()
        self._spent_before: int | None = None
        self._epoch = 0
        self._closed = False
        with resources._condition:
            resources._register_fresh_revision_locked(revision)

    @property
    def max_bytes(self) -> int:
        return self._cache.max_bytes

    @property
    def epoch(self) -> int:
        with self._lock:
            return self._epoch

    @property
    def resident_budget_bytes(self) -> int:
        return self._resources.resident_quota_for(self._resources.visible_count)

    @property
    def bytes_used(self) -> int:
        return self._cache.owner_stats(self._owner)[1]

    def __len__(self) -> int:
        return self._cache.owner_stats(self._owner)[0]

    def available_stream_bytes(self) -> int:
        return self._resources.stream_quota_for(self._resources.visible_count)

    def available_planning_bytes(self, reservation: object) -> int:
        with defer_image_disposal(), self._lock:
            if self._closed or not self._resources.is_valid(self._revision):
                return 0
            return self._cache.available_planning_bytes(reservation, owner=self._owner)

    def reserve_stream_plan(self, reservation, frames, scale_percent, screen_dpr, *, cap_to_native=False) -> bool:
        with defer_image_disposal(), self._lock, self._resources._condition:
            if self._closed or not self._resources._is_valid_locked(self._revision):
                return False
            return self._cache.reserve_stream_plan(
                reservation, {(self._revision, key): size for key, size in frames.items()},
                scale_percent, screen_dpr, cap_to_native=cap_to_native, owner=self._owner,
            )

    def release_stream_plan(self, reservation: object) -> None:
        with defer_image_disposal(), self._lock:
            self._cache.release_stream_plan(reservation, owner=self._owner)

    def lend_resident_tail(self, reservation, protected):
        with defer_image_disposal(), self._lock:
            if self._closed or not self._resources.is_valid(self._revision):
                return {}
            return self._cache.lend_resident_tail(
                reservation, tuple(((self._revision, key[0]), *key[1:]) for key in protected), owner=self._owner,
            )

    def restore_resident_tail(self, reservation, lent):
        with defer_image_disposal(), self._lock:
            if self._closed or not self._resources.is_valid(self._revision):
                self._cache.release_stream_plan(reservation, owner=self._owner)
                return
            self._cache.restore_resident_tail(
                reservation, lent, owner=self._owner, owner_quota=self.resident_budget_bytes,
            )

    def get(self, identity: object, scale_percent: int, screen_dpr: float, *, cap_to_native: bool = False) -> QImage | None:
        with defer_image_disposal(), self._lock:
            if self._closed or not self._resources.is_valid(self._revision):
                return None
            return self._cache.get(
                (self._revision, identity), scale_percent, screen_dpr, cap_to_native=cap_to_native, owner=self._owner,
            )

    def get_ready(self, key, **kwargs):
        with defer_image_disposal(), self._lock:
            if self._closed or not self._resources.is_valid(self._revision):
                return None
            return self._cache.get_ready(
                ((self._revision, key[0]), *key[1:]), owner=self._owner,
                owner_quota=self.resident_budget_bytes if kwargs.get("resident", False) else None, **kwargs,
            )

    def cached_frame(self, key):
        with defer_image_disposal(), self._lock:
            if self._closed or not self._resources.is_valid(self._revision):
                return None
            return self._cache.cached_frame(((self._revision, key[0]), *key[1:]))

    def contains_ready_key(self, key) -> bool:
        with defer_image_disposal(), self._lock:
            return (
                not self._closed and self._resources.is_valid(self._revision)
                and self._cache.contains_ready_key(((self._revision, key[0]), *key[1:]))
            )

    def contains_ready(self, identity, scale_percent, screen_dpr, *, cap_to_native=False) -> bool:
        return self.contains_ready_key((identity, scale_percent, round(screen_dpr * 1000), cap_to_native))

    def are_frames_cached(self, keys) -> bool:
        with defer_image_disposal(), self._lock:
            return (
                not self._closed and self._resources.is_valid(self._revision)
                and self._cache.are_frames_cached(tuple(((self._revision, key[0]), *key[1:]) for key in keys))
            )

    def put(self, identity, scale_percent, screen_dpr, surface, *, epoch=None, **kwargs) -> bool:
        with defer_image_disposal(), self._lock, self._resources._condition:
            if (self._closed or (epoch is not None and epoch != self._epoch)
                    or not self._resources._is_valid_locked(self._revision)):
                return False
            return self._cache.put(
                (self._revision, identity), scale_percent, screen_dpr, surface, owner=self._owner,
                owner_quota=self.resident_budget_bytes, stream_quota=self.available_stream_bytes(), **kwargs,
            )

    def demote_resident_except(self, **kwargs) -> int:
        with defer_image_disposal(), self._lock:
            return self._cache.demote_resident_except(owner=self._owner, **kwargs)

    def trim_spent_streams(self, actions: frozenset[object], *, before: int | None = None) -> None:
        """Return cold pixels on the ordinary lane, yielding to each new decode."""
        with self._lock:
            active = bool(self._spent_actions)
            self._spent_actions = actions
            self._spent_before = before
            if actions and not self._closed and not active:
                self._schedule_trim()

    def _schedule_trim(self) -> None:
        try:
            self._resources.schedule(self._owner, self._trim_one, strip=False, priority=3)
        except (PreloadCancelled, RuntimeError):
            # Shutdown or a worker start failure can leave the LRU to reclaim them.
            self._spent_actions = frozenset()

    def _trim_one(self) -> None:
        with defer_image_disposal(), self._lock:
            if (self._closed or not self._spent_actions
                    or not self._resources.is_valid(self._revision)):
                return
            if self._cache.discard_spent_cell(self._owner, self._spent_actions, before=self._spent_before):
                self._schedule_trim()
            else:
                self._spent_actions = frozenset()

    def clear(self) -> None:
        with defer_image_disposal(), self._lock:
            self._spent_actions = frozenset()
            self._epoch += 1
            self._cache.release_owner(self._owner)

    def close(self) -> None:
        with defer_image_disposal(), self._lock:
            self._closed = True
            self._retire.detach()
            self.clear()


_current_session: ContextVar[DecodeSession | None] = ContextVar("render_decode_session", default=None)
_current_reads: ContextVar[dict[tuple[PackRevision, object], _ImageRead] | None] = ContextVar(
    "render_decode_reads", default=None,
)


@dataclass(eq=False)
class _DirectoryRead:
    directories: frozenset[Path]
    excluded: frozenset[Path]
    revoked: bool = False
    closed: bool = False
    running: int = 0
    drained: Event = field(default_factory=Event)

    def covers(self, root: Path) -> bool:
        return (not any(root.is_relative_to(path) for path in self.excluded)
                and any(directory.is_relative_to(root) or root.is_relative_to(directory)
                        for directory in self.directories))


_preparing_directory: ContextVar[_DirectoryRead | None] = ContextVar("preparing_directory", default=None)


@dataclass
class _ImageRead:
    future: Future[QImage]
    held: int = 0
    consumers: int = 0
    finished: bool = False
    cache_raw: bool = False
    seeded: bool = False
    image: QImage | None = None


@dataclass
class _StripCredit:
    resources: SharedRenderResources
    remaining: int


@dataclass(frozen=True)
class _StripSubmission:
    priority: int
    queued_at: float
    amount: int
    work: Callable[[], None]
    queue_failure: Callable[[Exception], None] | None


_strip_credit: ContextVar[_StripCredit | None] = ContextVar("render_strip_credit", default=None)


class _SpareStrip(NamedTuple):
    storage: QByteArray
    exporter: ReferenceType
    revision: PackRevision


def take_strip_buffer(size: int) -> QByteArray | None:
    """Return an empty or reusable block only for a prepaid transient strip.

    The decoder overwrites all pixels. A QImage copy or any outstanding slice
    keeps the previous exporter alive and prevents reuse, even after eviction.
    """
    credit = _strip_credit.get()
    session = _current_session.get()
    reads = _current_reads.get()
    if credit is None or session is None or session.resources is not credit.resources or not reads:
        return None
    resources = session.resources
    with resources._condition:
        if (size > resources.decode_budget_bytes // 8 or not resources._is_valid_locked(session.revision)
                or not any(key[0] == session.revision and not r.finished and not r.cache_raw and r.held >= size
                           for key, r in reads.items())):
            return None
        spare, resources._strip_buffer = resources._strip_buffer, None
        if (spare is not None and spare.storage.size() == size
                and spare.revision == session.revision and spare.exporter() is None):
            return spare.storage
    return QByteArray()


@dataclass
class _ReloadBatch:
    pet_id: str | None
    candidates: dict[tuple[Path, str, str], PackRevision] = field(default_factory=dict)
    closed: bool = False


class DecodeSession:
    """Hold one instance's render claims and track its running file work."""

    def __init__(self, resources: SharedRenderResources, instance_id: str, revision: PackRevision) -> None:
        self.resources = resources
        self.instance_id = instance_id
        self.revision = revision
        self.surface_cache = ScopedSurfaceCache(resources, revision)
        self._closed = False
        self._visible = True
        self._running = 0
        self._drained = Event()
        self._drained.set()

    def set_visible(self, visible: bool) -> None:
        with self.resources._condition:
            self._visible = visible

    @contextmanager
    def processing(self) -> Iterator[None]:
        resources = self.resources
        with resources._condition:
            if self._closed:
                raise PreloadCancelled("Render session detached")
            resources._begin_read_locked(self.revision)
            self._running += 1
            self._drained.clear()
        token = _current_session.set(self)
        reads: dict[tuple[PackRevision, object], _ImageRead] = {}
        read_token = _current_reads.set(reads)
        try:
            yield
        finally:
            _current_reads.reset(read_token)
            _current_session.reset(token)
            with defer_image_disposal(), resources._condition:
                for key, reading in reads.items():
                    reading.consumers -= 1
                    resources._release_image_read_locked(key, reading)
                self._running -= 1
                if self._running == 0:
                    self._drained.set()
                resources._end_read_locked(self.revision)

    def detach(self) -> Event | None:
        with defer_image_disposal(), self.resources._condition:
            self._closed = True
            if self in self.resources._sessions:
                self.resources._sessions.remove(self)
                self.resources._retire_raw_if_unused_locked(self.revision)
            drained = self._drained if self._running else None
        self.surface_cache.close()
        return drained


class SharedRenderResources:
    """Own the memory and workers shared by all pets in one application."""

    def __init__(
        self, *, surface_cache_bytes: int | None = None, decode_budget_bytes: int | None = None,
        strip_workers: int = _STRIP_WORKER_COUNT, memory_bytes: int | None = None,
    ) -> None:
        self.memory_bytes = _system_memory_bytes() if memory_bytes is None else memory_bytes
        memory = self.memory_bytes
        high_memory = memory is not None and memory >= 15 * 1024**3
        low_memory = memory is not None and memory <= 8 * 1024**3
        surface_budget = _surface_budget_bytes(memory)
        decode_budget = (800 if high_memory else 384 if low_memory else 544) * 1024**2
        self.surface_cache = SurfaceCache(surface_budget if surface_cache_bytes is None else surface_cache_bytes)
        self.decode_budget_bytes = decode_budget if decode_budget_bytes is None else max(1, decode_budget_bytes)
        self._ordinary = _DecodeLane("DesktopCompanionSharedAtlas", 1)
        self._strip_limit = min(6, max(1, strip_workers))
        self._strips = _DecodeLane("DesktopCompanionSharedStrip", self._strip_limit)
        self._condition = Condition()
        self._strip_pending: dict[object, _StripSubmission] = {}
        self._strip_running = 0
        self._peak_strip_rows = 0
        self._sessions: set[DecodeSession] = set()
        self._active: dict[PackRevision, tuple[int, Event]] = {}
        self._current: dict[tuple[Path, str, str], PackRevision] = {}
        self._directory_reads: set[_DirectoryRead] = set()
        self._directory_changes: dict[object, Path] = {}
        self._reload_batch = ContextVar("render_reload_batch", default=None)
        self._live_revisions: set[PackRevision] = set()
        self._superseded_revisions: set[PackRevision] = set()
        self._raw_retire_when_idle: set[PackRevision] = set()
        self._epoch = 0
        self._inflight: dict[tuple[PackRevision, object], _ImageRead] = {}
        self._raw_owners: dict[PackRevision, object] = {}
        self._decode_bytes = 0
        self._strip_buffer: _SpareStrip | None = None
        self._raw_insertions = 0
        self._closed = False

    @property
    def visible_count(self) -> int:
        with self._condition:
            return len({session.instance_id for session in self._sessions if session._visible})

    def resident_quota_for(self, visible_count: int) -> int:
        return self.surface_cache.resident_budget_bytes // max(1, visible_count)

    def stream_quota_for(self, visible_count: int) -> int:
        budget = self.surface_cache.max_bytes - self.surface_cache.resident_budget_bytes
        return budget // max(1, visible_count)

    def capacity(self, *, uhd: bool = False) -> tuple[int, int]:
        low_memory = self.memory_bytes is not None and self.memory_bytes <= 8 * 1024**3
        return (2 if low_memory or uhd else 3), 6

    def evaluate_spawn_capacity(
        self, active_count: int, *, uhd: bool = False, required_bytes: int = 0, decode_bytes: int = 0,
        allow_above_soft: bool = False,
    ) -> RenderCapacity:
        soft, hard = self.capacity(uhd=uhd)
        reason = None
        if active_count >= hard:
            reason = "hard_limit"
        elif required_bytes > self.surface_cache.max_bytes or decode_bytes > self.decode_budget_bytes:
            reason = "budget"
        elif active_count >= soft and not allow_above_soft:
            reason = "soft_limit"
        return RenderCapacity(reason is None, soft, hard, reason)

    @staticmethod
    def _source_key(revision: PackRevision) -> tuple[Path, str, str]:
        return revision.source, revision.tier, revision.overlay_fingerprint

    def bind_catalog(
        self, catalog: AnimationCatalog, *, reload: bool = False, use_reload_batch: bool = True,
    ) -> PackRevision:
        base = catalog.source_revision(refresh=reload and catalog.pack_revision is not None)
        key = self._source_key(base)
        batch = self._reload_batch.get() if use_reload_batch else None
        with defer_image_disposal(), self._condition:
            if self._closed or (batch is not None and batch.closed):
                raise PreloadCancelled("Render preparation retired")
            registry = (batch.candidates if batch is not None and batch.pet_id in (None, base.pet_id)
                        else self._current)
            lease = _preparing_directory.get()
            if lease is not None and lease.revoked:
                raise DirectoryReadUnavailable("Pack changed during preparation")
            revision = registry.get(key)
            if reload or revision not in self._live_revisions or revision in self._superseded_revisions:
                previous = revision
                self._epoch += 1
                revision = PackRevision(*key, self._epoch, base.asset_directories, base.pet_id)
                if registry is self._current:
                    # Ordinary inspection observes one source and tier. A full
                    # scan can also reconcile changes to the selected source.
                    self._retire_replaced_locked({key: revision}, source_and_tier=key[:2])
                elif previous is not None and previous in self._live_revisions:
                    self._superseded_revisions.add(previous)
                    self._retire_raw_if_unused_locked(previous)
                registry[key] = revision
                self._live_revisions.add(revision)
        catalog.bind_render_resources(self, revision)
        return revision

    def _retire_replaced_locked(
        self, candidates: dict[tuple[Path, str, str], PackRevision], *,
        inspected: tuple[PackRevision, ...] = (), pet_id: str | None = None,
        still_available: set[str] | None = None, source_and_tier: tuple[Path, str] | None = None,
    ) -> None:
        represented = {revision.pet_id or revision.source for revision in (*candidates.values(), *inspected)}
        retained = {self._source_key(revision) for revision in inspected}
        for key, old in tuple(self._current.items()):
            if pet_id not in (None, old.pet_id) or (source_and_tier is not None and key[:2] != source_and_tier):
                continue
            replaced = key in candidates and candidates[key] != old
            displaced = (old.pet_id or old.source) in represented and key not in candidates and key not in retained
            removed = still_available is not None and old.pet_id and old.pet_id not in still_available
            if replaced or displaced or removed:
                del self._current[key]
                self._superseded_revisions.add(old)
                self._retire_raw_if_unused_locked(old)

    @contextmanager
    def reloading(self, pet_id: str | None):
        """Use fresh epochs from the first validation read; publish only on commit."""
        batch = _ReloadBatch(pet_id)
        candidates = batch.candidates
        token = self._reload_batch.set(batch)
        published = False

        def publish(snapshot: PetRegistrySnapshot | None = None) -> None:
            nonlocal published
            inspected = () if snapshot is None else tuple(
                revision for revision in snapshot.inspected_revisions if pet_id in (None, revision.pet_id)
            )
            still_available = None
            if snapshot is not None and snapshot.scan_complete:
                still_available = {pet.pet_id for pet in snapshot.pets} | snapshot.unavailable_pet_ids
            with defer_image_disposal(), self._condition:
                batch.closed = True
                self._retire_replaced_locked(candidates, inspected=inspected, pet_id=pet_id,
                                             still_available=still_available)
                for key, candidate in candidates.items():
                    if still_available is not None and candidate.pet_id and candidate.pet_id not in still_available:
                        self._superseded_revisions.add(candidate)
                        self._retire_raw_if_unused_locked(candidate)
                    else:
                        self._current[key] = candidate
                published = True

        try:
            yield publish
        finally:
            self._reload_batch.reset(token)
            with self._condition:
                batch.closed = True
                abandoned = () if published else tuple(candidates.values())
            for revision in abandoned:
                self.invalidate_revision(revision)

    @staticmethod
    def current_session() -> DecodeSession | None:
        return _current_session.get()

    def open_session(self, instance_id: str, revision: PackRevision) -> DecodeSession:
        with self._condition:
            self._register_fresh_revision_locked(revision)
            if not self._is_valid_locked(revision) or revision in self._superseded_revisions:
                raise PreloadCancelled("Pack revision retired")
            session = DecodeSession(self, instance_id, revision)
            self._sessions.add(session)
            self._raw_retire_when_idle.discard(revision)
            return session

    def _register_fresh_revision_locked(self, revision: PackRevision) -> None:
        # Standalone callers can introduce an explicit fresh epoch. The high-water
        # mark ensures an invalidated epoch cannot register itself again.
        if not self._closed and revision.reload_epoch > self._epoch:
            self._epoch = revision.reload_epoch
            self._live_revisions.add(revision)

    def schedule(self, owner: object, work: Callable[[], None], *, strip: bool, priority: int) -> None:
        if strip:
            self.schedule_strip(owner, work, priority=priority, amount=0)
        else:
            self._ordinary.schedule(owner, priority, work)

    def schedule_strip(
        self, owner: object, work: Callable[[], None], *, priority: int, amount: int,
        queue_failure: Callable[[Exception], None] | None = None,
    ) -> None:
        """Submit a strip. Deferred failures can only enqueue notification under the budget lock."""
        with defer_image_disposal(), self._condition:
            if self._closed:
                raise PreloadCancelled("Shared strip lane closed")
            previous = self._strip_pending.get(owner)
            submission = self._strip_pending[owner] = _StripSubmission(
                priority, previous.queued_at if previous else monotonic(),
                min(self.decode_budget_bytes, max(0, amount)), work, queue_failure,
            )
            try:
                self._admit_strips_locked(submission)
            except BaseException:
                if previous is not None:
                    self._strip_pending[owner] = previous
                raise

    def cancel_scheduled_strip(self, owner: object) -> None:
        with self._condition:
            self._strip_pending.pop(owner, None)

    def _charge_decode_locked(self, amount: int) -> None:
        self._decode_bytes += amount
        if (self._strip_buffer is not None
                and self._decode_bytes + self._strip_buffer.storage.size() > self.decode_budget_bytes):
            self._drop_strip_buffer_locked()

    def _drop_strip_buffer_locked(self) -> None:
        if self._strip_buffer is not None:
            _discard_pixels(self._strip_buffer)
            self._strip_buffer = None

    def _admit_strips_locked(self, submitting: _StripSubmission | None = None) -> None:
        while not self._closed and self._strip_running < self._strip_limit:
            free = self.decode_budget_bytes - self._decode_bytes
            now = monotonic()
            candidates = ((owner, entry) for owner, entry in self._strip_pending.items() if entry.amount <= free)
            best = min(candidates, key=lambda item: (
                max(0, item[1].priority - int(now - item[1].queued_at)), item[1].queued_at,
            ), default=None)
            if best is None:
                return
            owner, entry = best
            del self._strip_pending[owner]
            credit = _StripCredit(self, entry.amount)
            self._charge_decode_locked(entry.amount)
            self._strip_running += 1
            try:
                self._strips.schedule(
                    object(), entry.priority,
                    lambda run=entry.work, budget=credit: self._run_strip(run, budget),
                )
            except BaseException as error:
                self._decode_bytes -= entry.amount
                self._strip_running -= 1
                self._condition.notify_all()
                if entry is submitting or not isinstance(error, Exception):
                    raise
                if entry.queue_failure is not None:
                    entry.queue_failure(error)
                else:
                    _LOG.exception("Could not start a worker for a queued atlas strip")
                continue
            self._peak_strip_rows = max(self._peak_strip_rows, self._strip_running)

    def _run_strip(self, work: Callable[[], None], credit: _StripCredit) -> None:
        token = _strip_credit.set(credit)
        try:
            work()
        finally:
            _strip_credit.reset(token)
            retiring = None
            with defer_image_disposal(), self._condition:
                if self._strip_running == 1 and not self._strip_pending and self._strip_buffer is not None:
                    # Releasing a large allocation can take several milliseconds.
                    # Keep its credit until disposal finishes outside the lock.
                    retiring = self._strip_buffer.storage.size()
                    self._decode_bytes += retiring
                    self._drop_strip_buffer_locked()
                else:
                    self._finish_strip_locked(credit.remaining)
            if retiring is not None:
                with defer_image_disposal(), self._condition:
                    self._finish_strip_locked(credit.remaining + retiring)

    def _finish_strip_locked(self, amount: int) -> None:
        self._decode_bytes -= amount
        self._strip_running -= 1
        self._condition.notify_all()
        self._admit_strips_locked()
        if not self._strip_running:
            self._drop_strip_buffer_locked()

    def metrics(self) -> dict[str, int]:
        with defer_image_disposal(), self._condition:
            return {
                "decode_bytes": self._decode_bytes,
                "spare_strip_bytes": self._strip_buffer.storage.size() if self._strip_buffer is not None else 0,
                "inflight_reads": len(self._inflight),
                "composition_leases": sum(read.consumers for read in self._inflight.values()),
                "active_strip_rows": self._strip_running,
                "queued_strip_rows": len(self._strip_pending),
                "raw_owners": len(self._raw_owners),
                "raw_insertions": self._raw_insertions,
                "planned_surface_bytes": self.surface_cache.planned_stream_bytes,
                "live_revisions": len(self._live_revisions),
                "surface_bytes": self.surface_cache.bytes_used,
                "peak_strip_rows": self._peak_strip_rows,
                "strip_workers": self._strip_limit,
            }

    def is_valid(self, revision: PackRevision) -> bool:
        with self._condition:
            return self._is_valid_locked(revision)

    def _is_valid_locked(self, revision: PackRevision) -> bool:
        return not self._closed and revision in self._live_revisions

    def _begin_read_locked(self, revision: PackRevision) -> None:
        if not self._is_valid_locked(revision):
            raise PreloadCancelled("Pack revision retired")
        active = self._active.get(revision)
        self._active[revision] = (1, Event()) if active is None else (active[0] + 1, active[1])

    def _end_read_locked(self, revision: PackRevision) -> None:
        count, drained = self._active[revision]
        if count == 1:
            del self._active[revision]
            if revision in self._raw_retire_when_idle:
                self._retire_raw_if_unused_locked(revision)
            drained.set()
        else:
            self._active[revision] = count - 1, drained

    def invalidate_revision(self, revision: PackRevision, *, only_if_unused: bool = False) -> Event | None:
        with defer_image_disposal(), self._condition:
            affected = tuple(session for session in self._sessions if session.revision == revision)
            if only_if_unused and affected:
                if revision in self._live_revisions:
                    self._superseded_revisions.add(revision)
                return None
            key = self._source_key(revision)
            self._epoch = max(self._epoch, revision.reload_epoch)
            self._live_revisions.discard(revision)
            self._superseded_revisions.discard(revision)
            self._raw_retire_when_idle.discard(revision)
            if self._current.get(key) == revision:
                del self._current[key]
            self._release_raw_owner_locked(revision)
            active = self._active.get(revision)
            self._condition.notify_all()
        for session in affected:
            session.surface_cache.clear()
        return active[1] if active is not None else None

    def revisions_for_directory(self, directory: Path) -> tuple[PackRevision, ...]:
        root = directory.resolve()
        with self._condition:
            revisions = self._live_revisions | self._active.keys()
            revisions.update(session.revision for session in self._sessions)
        return tuple(revision for revision in revisions if (
            revision.source.is_relative_to(root)
            or any(path.is_relative_to(root) for path in revision.asset_directories)
        ))

    def invalidate_directory(self, directory: Path) -> tuple[Event, ...]:
        return tuple(event for revision in self.revisions_for_directory(directory) if (
            event := self.invalidate_revision(revision)
        ) is not None)

    @contextmanager
    def directory_read(
        self, directories: frozenset[Path], *, excluded_directories: frozenset[Path] = frozenset(),
        allowed_changes: frozenset[object] = frozenset(),
    ):
        """Register before scheduling. Hold the barrier until the final worker exits."""
        lease = _DirectoryRead(directories, excluded_directories)
        with self._condition:
            if self._closed or any(owner not in allowed_changes and lease.covers(root)
                                   for owner, root in self._directory_changes.items()):
                raise DirectoryReadUnavailable("Pack directory is changing")
            self._directory_reads.add(lease)

        def run[T](work: Callable[[], T]) -> T:
            with self._condition:
                if lease.closed or lease.revoked:
                    raise DirectoryReadUnavailable("Pack changed during preparation")
                lease.running += 1
                lease.drained.clear()
            token = _preparing_directory.set(lease)
            try:
                return work()
            finally:
                _preparing_directory.reset(token)
                with self._condition:
                    lease.running -= 1
                    if not lease.running:
                        lease.drained.set()
                        if lease.closed:
                            self._directory_reads.discard(lease)

        try:
            yield run
            if lease.revoked:
                raise DirectoryReadUnavailable("Pack changed during preparation")
        finally:
            with self._condition:
                lease.closed = True
                if not lease.running:
                    self._directory_reads.discard(lease)
                    lease.drained.set()

    def close_directory(self, owner: object, directory: Path) -> tuple[Event, ...]:
        """Close admission and collect pre-binding readers in one critical section."""
        root = directory.resolve()
        with self._condition:
            self._directory_changes[owner] = root
            leases = [lease for lease in self._directory_reads if lease.covers(root)]
            for lease in leases:
                lease.revoked = True
            return tuple(lease.drained for lease in leases)

    def reopen_directories(self, owners: Iterable[object]) -> None:
        with self._condition:
            for owner in owners:
                self._directory_changes.pop(owner, None)

    def raw_image_cached(self, revision: PackRevision, key: object) -> bool:
        return self.raw_image(revision, key) is not None

    def raw_image(self, revision: PackRevision, key: object) -> QImage | None:
        with defer_image_disposal(), self._condition:
            if self._is_valid_locked(revision):
                return self.surface_cache.get((revision, ("raw", key)), 0, 0)
        return None

    def seed_raw_image(self, revision: PackRevision, key: object, image: QImage) -> None:
        with defer_image_disposal(), self._condition:
            self._seed_raw_locked(revision, key, image)

    def _seed_raw_locked(self, revision: PackRevision, key: object, image: QImage) -> bool:
        # Atlas keys are strings, sharded rows use (atlas, row). Only a full
        # atlas can borrow unused resident capacity. SurfaceCache checks the
        # actual byte cost and all outstanding plans atomically with insertion.
        borrow = image.sizeInBytes() > self.stream_quota_for(1)
        if not self._is_valid_locked(revision) or (borrow and not isinstance(key, str)):
            return False
        identity = revision, ("raw", key)
        if self.surface_cache.get(identity, 0, 0) is not None:
            return True
        owner = self._raw_owners.get(revision) or object()
        if not self.surface_cache.put(identity, 0, 0, image, owner=owner,
                                      stream_quota=self.stream_quota_for(self.visible_count), borrow_raw=borrow):
            return False
        self._raw_owners[revision] = owner
        self._raw_insertions += 1
        return True

    def _release_raw_owner_locked(self, revision: PackRevision) -> None:
        raw_owner = self._raw_owners.pop(revision, None)
        if raw_owner is not None:
            self.surface_cache.release_owner(raw_owner)

    def _retire_raw_if_unused_locked(self, revision: PackRevision) -> None:
        if any(session.revision == revision for session in self._sessions):
            return
        if revision in self._active:
            self._raw_retire_when_idle.add(revision)
            return
        if revision in self._superseded_revisions:
            self._live_revisions.discard(revision)
            self._superseded_revisions.discard(revision)
            key = self._source_key(revision)
            if self._current.get(key) == revision:
                del self._current[key]
            self._condition.notify_all()
        self._raw_retire_when_idle.discard(revision)
        self._release_raw_owner_locked(revision)

    def raw_image_pending(self, revision: PackRevision, key: object) -> bool:
        with self._condition:
            reading = self._inflight.get((revision, key))
            return reading is not None and not reading.finished

    def _release_image_read_locked(self, key: tuple[PackRevision, object], reading: _ImageRead) -> None:
        if reading.finished and not reading.consumers:
            self._decode_bytes -= reading.held
            # Keep at most one block in unused budget while other strips run.
            # It never displaces a pending read or survives the last worker.
            if (self._strip_running and self._strip_buffer is None and not reading.cache_raw
                    and self._is_valid_locked(key[0])):
                storage = getattr(reading.image, "_strip_block", None)
                if storage is not None and storage.size() <= min(reading.held, self.decode_budget_bytes // 8):
                    self._strip_buffer = _SpareStrip(storage, ref(reading.image._strip_storage.obj), key[0])
            _discard_pixels(self._inflight.pop(key))
            self._condition.notify_all()
            self._admit_strips_locked()

    def _check_composition_budget(self, owned_bytes: int, wanted_bytes: int) -> None:
        if owned_bytes + wanted_bytes > self.decode_budget_bytes:
            raise DecodeBudgetExceeded("Atlas composition exceeds the shared decode budget")
        if owned_bytes and self._decode_bytes + wanted_bytes > self.decode_budget_bytes:
            raise DecodeBudgetBusy("Atlas composition is waiting for another reader's decode budget")

    def try_reserve_strip_scratch(self, revision: PackRevision, key: object, amount: int) -> bool:
        """Charge a short conversion overlap to the live read without waiting."""
        with defer_image_disposal(), self._condition:
            reading = self._inflight.get((revision, key))
            if (reading is None or reading.finished or not reading.held or amount <= 0
                    or self._decode_bytes + amount > self.decode_budget_bytes):
                return False
            self._charge_decode_locked(amount)
            reading.held += amount
            return True

    def read_image(
        self, revision: PackRevision, key: object, amount: int, read: Callable[[], QImage], *,
        keep_for_composition: bool = False, cache_raw: bool = True,
    ) -> QImage:
        decoded_key = revision, key
        surface_key = revision, ("raw", key)
        session = self.current_session()
        leased = _current_reads.get() if session is not None and session.resources is self else None
        credit = _strip_credit.get()
        if credit is not None and credit.resources is not self:
            credit = None
        with defer_image_disposal(), self._condition:
            if not self._is_valid_locked(revision):
                raise PreloadCancelled("Pack revision retired")
            reading = self._inflight.get(decoded_key)
            producer = reading is None
            if producer:
                cached = self.surface_cache.get(surface_key, 0, 0)
                if cached is not None:
                    return cached
                if amount > self.decode_budget_bytes:
                    raise DecodeBudgetExceeded("Atlas image exceeds the shared decode budget")
            owned_bytes = sum(item.held for item in leased.values()) if leased else 0
            if not producer and not (reading.held or reading.finished):
                self._check_composition_budget(owned_bytes, amount)
            if producer:
                prepaid = min(credit.remaining, amount) if credit is not None else 0
                needed = amount - prepaid
                if owned_bytes + amount > self.decode_budget_bytes:
                    raise DecodeBudgetExceeded("Atlas composition exceeds the shared decode budget")
                self._check_composition_budget(owned_bytes, needed)
                if credit is not None and self._decode_bytes + needed > self.decode_budget_bytes:
                    raise DecodeBudgetBusy("Atlas strip exceeded its admitted decode budget")
                reading = self._inflight[decoded_key] = _ImageRead(Future(), cache_raw=cache_raw)
                self._begin_read_locked(revision)
                charged = self._decode_bytes + needed <= self.decode_budget_bytes
                if charged:
                    self._charge_decode_locked(needed)
                    reading.held = amount
                    if credit is not None:
                        credit.remaining -= prepaid
            elif cache_raw:
                reading.cache_raw = True
                if reading.image is not None and not reading.seeded:
                    reading.seeded = self._seed_raw_locked(revision, key, reading.image)
            if keep_for_composition and leased is not None and decoded_key not in leased:
                reading.consumers += 1
                leased[decoded_key] = reading
            if not producer and credit is not None and credit.remaining:
                # A subscriber follows the producer's reservation. Release its own
                # admission credit before waiting on an ordinary-lane producer.
                self._decode_bytes -= credit.remaining
                credit.remaining = 0
                self._condition.notify_all()
                self._admit_strips_locked()
        if not producer:
            return reading.future.result()
        try:
            if not charged:
                with defer_image_disposal(), self._condition:
                    self._condition.wait_for(lambda: (
                        not self._is_valid_locked(revision)
                        or self._decode_bytes + needed <= self.decode_budget_bytes
                    ))
                    if not self._is_valid_locked(revision):
                        raise PreloadCancelled("Pack revision retired")
                    self._charge_decode_locked(needed)
                    reading.held = amount
            image = read()
            with defer_image_disposal(), self._condition:
                # The source WebP pixels have been released. Charge only the
                # padded image for the remainder of a shared composition lease.
                storage = getattr(image, "_strip_storage", None)
                retained = len(storage) if storage is not None else amount
                if 0 < retained < reading.held:
                    self._decode_bytes -= reading.held - retained
                    reading.held = retained
                    self._condition.notify_all()
                    self._admit_strips_locked()
                reading.image = image
                if reading.cache_raw and not reading.seeded:
                    reading.seeded = self._seed_raw_locked(revision, key, image)
            reading.future.set_result(image)
            return image
        except BaseException as error:
            reading.future.set_exception(error)
            raise
        finally:
            with defer_image_disposal(), self._condition:
                reading.finished = True
                self._release_image_read_locked(decoded_key, reading)
                self._end_read_locked(revision)

    def begin_shutdown(self) -> None:
        """Stop admission without waiting for running reads or detaching their owners."""
        with defer_image_disposal(), self._condition:
            self._closed = True
            self._drop_strip_buffer_locked()
            self._strip_pending.clear()
            self._condition.notify_all()
        self._ordinary.shutdown()
        # Already admitted rows must release their decode credits.
        self._strips.shutdown(drain=True)

    def shutdown(self) -> None:
        self.begin_shutdown()
        with defer_image_disposal(), self._condition:
            sessions = tuple(self._sessions)
            self._live_revisions.clear()
            self._superseded_revisions.clear()
            self._current.clear()
            self._raw_owners.clear()
            self._raw_retire_when_idle.clear()
            self._condition.notify_all()
        for session in sessions:
            session.detach()
        self.surface_cache.clear()

    def wait_for_workers(self, deadline: float | None = None) -> bool:
        ordinary_drained = self._ordinary.wait_for_workers(deadline)
        strips_drained = self._strips.wait_for_workers(deadline)
        return ordinary_drained and strips_drained

"""Lightweight WAV speech-activity envelope for natural lip-sync pacing."""

from __future__ import annotations

import array
from concurrent.futures import CancelledError, Future
from dataclasses import dataclass
from functools import lru_cache
import math
from pathlib import Path
import sys
from threading import Condition, Event, Thread, local
import wave


_BUCKET_MS = 25
_BRIDGE_SILENCE_BUCKETS = 6  # <= 150ms inter-syllable consonant gaps stay continuous
_OPEN_PEAK_RATIO = 0.045
_CLOSE_PEAK_RATIO = 0.025
_MIN_OPEN_RMS = 0.008
_MIN_CLOSE_RMS = 0.004
_MAX_PENDING_REQUESTS = 32
_CHUNK_BYTES = 128 * 1024
_analysis = local()


@dataclass(frozen=True, slots=True)
class SpeechEnvelope:
    """Precomputed 25ms speech-activity buckets and cumulative active speech clock."""

    bucket_ms: int
    active: tuple[bool, ...]
    cumulative_active_ms: tuple[int, ...]
    continuous: bool = False

    @classmethod
    def make_continuous(cls) -> SpeechEnvelope:
        return cls(bucket_ms=_BUCKET_MS, active=(), cumulative_active_ms=(), continuous=True)

    def sample(self, elapsed_ms: int, *, speech_start_ms: int = 0) -> tuple[bool, int]:
        """Return (mouth_active, active_speech_ms) at the given utterance elapsed time."""
        clamped = max(0, elapsed_ms)
        if self.continuous or not self.active:
            return True, max(0, clamped - speech_start_ms)
        idx = clamped // self.bucket_ms
        active = idx < len(self.active) and self.active[idx]
        return active, max(0, self._clock(clamped) - self._clock(max(0, speech_start_ms)))

    def _clock(self, elapsed: int) -> int:
        idx, within = divmod(elapsed, self.bucket_ms)
        if idx >= len(self.active):
            return self.cumulative_active_ms[-1] + (self.bucket_ms if self.active[-1] else 0)
        return self.cumulative_active_ms[idx] + (within if self.active[idx] else 0)


def load_speech_envelope(path: Path) -> SpeechEnvelope:
    """Return a cached speech-activity envelope for a WAV voice clip."""
    try:
        stat = path.stat()
        return _cached_speech_envelope(str(path), stat.st_mtime_ns, stat.st_ctime_ns, stat.st_size)
    except (OSError, wave.Error, EOFError):
        return SpeechEnvelope.make_continuous()


class _EnvelopeWorker:
    """Queue one read per pending path and let each subscriber cancel independently."""

    def __init__(self) -> None:
        self._condition = Condition()
        self._pending: dict[Path, list[Future[SpeechEnvelope]]] = {}
        self._active: tuple[Path, Event] | None = None
        self._thread: Thread | None = None

    def submit(self, path: Path) -> Future[SpeechEnvelope]:
        job: Future[SpeechEnvelope] = Future()
        with self._condition:
            # A canceled utterance should free capacity even when an earlier
            # native read has not finished.
            for queued_path, jobs in tuple(self._pending.items()):
                remaining = [queued for queued in jobs if not queued.cancelled()]
                if remaining:
                    self._pending[queued_path] = remaining
                else:
                    del self._pending[queued_path]
            if sum(map(len, self._pending.values())) >= _MAX_PENDING_REQUESTS:
                job.set_result(SpeechEnvelope.make_continuous())
                return job
            self._pending.setdefault(path, []).append(job)
            if self._thread is None or not self._thread.is_alive():
                self._thread = Thread(target=self._run, name="DesktopCompanionSpeechEnvelope", daemon=True)
                self._thread.start()
            self._condition.notify()
        return job

    def release(self, directory: Path) -> tuple[Event, ...]:
        with self._condition:
            queued = [self._pending.pop(path) for path in tuple(self._pending) if path.is_relative_to(directory)]
            active = self._active
        # Future callbacks can submit work. Delivery must stay outside the lock.
        for jobs in queued:
            for job in jobs:
                job.cancel()
        return (active[1],) if active is not None and active[0].is_relative_to(directory) else ()

    def _run(self) -> None:
        while True:
            with self._condition:
                self._condition.wait_for(lambda: bool(self._pending))
                path = next(iter(self._pending))
                jobs = [job for job in self._pending.pop(path) if not job.cancelled()]
                if not jobs:
                    continue
                drained = Event()
                # Publish the active lease before opening the path. Queue
                # retirement can then cancel it or return its lease, with no gap.
                self._active = path, drained
            error = None
            # Keep individual futures cancellable until delivery. Cancellation
            # must escape the LRU function so a partial analysis is never cached.
            _analysis.jobs = jobs
            try:
                result = load_speech_envelope(path)
            except BaseException as failure:
                error = failure
            finally:
                del _analysis.jobs
                with self._condition:
                    self._active = None
                    drained.set()
            for job in jobs:
                if not job.set_running_or_notify_cancel():
                    continue
                if error is None:
                    job.set_result(result)
                else:
                    job.set_exception(error)


_worker = _EnvelopeWorker()


def request_speech_envelope(path: Path) -> Future[SpeechEnvelope]:
    return _worker.submit(path.resolve())


def release_speech_envelopes(directory: Path) -> tuple[Event, ...]:
    """Cancel queued clip analysis and drain started readers before a pack moves."""
    return _worker.release(directory)


@lru_cache(maxsize=128)
def _cached_speech_envelope(path_str: str, _mtime_ns: int, _ctime_ns: int, _size: int) -> SpeechEnvelope:
    with wave.open(path_str, "rb") as stream:
        channels = stream.getnchannels()
        sampwidth = stream.getsampwidth()
        framerate = stream.getframerate()
        nframes = stream.getnframes()
        if channels <= 0 or framerate <= 0 or nframes <= 0 or sampwidth not in {1, 2}:
            return SpeechEnvelope.make_continuous()
        frame_bytes = channels * sampwidth
        chunk_frames = max(1, _CHUNK_BYTES // frame_bytes)
        scale = 32768 if sampwidth == 2 else 128
        rms_values: list[float] = []
        position = bucket = energy = count = 0
        jobs = getattr(_analysis, "jobs", ())
        while position < nframes:
            if jobs and all(job.cancelled() for job in jobs):
                raise CancelledError()
            raw = stream.readframes(min(chunk_frames, nframes - position))
            if not raw or len(raw) % frame_bytes:
                return SpeechEnvelope.make_continuous()
            if sampwidth == 2 and sys.byteorder != "little":
                swapped = array.array("h", raw)
                swapped.byteswap()
                samples = memoryview(swapped)
            else:
                samples = memoryview(raw).cast("h" if sampwidth == 2 else "B")
            offset = 0
            while offset < len(samples):
                # The previous end is the next start, even at fractional rates.
                end = min(nframes, (bucket + 1) * framerate * _BUCKET_MS // 1000)
                take = min(len(samples) - offset, (end - position) * channels)
                part = samples[offset:offset + take]
                energy += math.sumprod(part, part)
                if sampwidth == 1:  # Unsigned PCM is centered on 128.
                    energy += 16384 * take - 256 * sum(part)
                offset += take
                count += take
                position += take // channels
                if position == end:
                    rms_values.append(math.sqrt(energy / count) / scale if count else 0.0)
                    bucket += 1
                    energy = count = 0

    if not rms_values:
        return SpeechEnvelope.make_continuous()

    peak = max(rms_values)
    # Pure digital silence (such as synthetic unit-test fixtures) falls back to continuous playback.
    if peak <= 1e-6:
        return SpeechEnvelope.make_continuous()

    open_thresh = max(peak * _OPEN_PEAK_RATIO, _MIN_OPEN_RMS)
    close_thresh = max(peak * _CLOSE_PEAK_RATIO, _MIN_CLOSE_RMS)
    raw_active: list[bool] = []
    speaking = False
    for rms in rms_values:
        if speaking:
            speaking = rms >= close_thresh
        else:
            speaking = rms >= open_thresh
        raw_active.append(speaking)

    # Bridge brief inter-syllable consonant gaps so mouth movement stays fluid during speech
    # while closing cleanly on real punctuation / breath pauses (> 150ms).
    smoothed = list(raw_active)
    n = len(smoothed)
    i = 0
    while i < n:
        if smoothed[i]:
            i += 1
            continue
        j = i
        while j < n and not smoothed[j]:
            j += 1
        if i > 0 and j < n and (j - i) <= _BRIDGE_SILENCE_BUCKETS:
            for k in range(i, j):
                smoothed[k] = True
        i = j

    cumulative: list[int] = []
    acc = 0
    for flag in smoothed:
        cumulative.append(acc)
        if flag:
            acc += _BUCKET_MS
    return SpeechEnvelope(
        bucket_ms=_BUCKET_MS,
        active=tuple(smoothed),
        cumulative_active_ms=tuple(cumulative),
        continuous=False,
    )

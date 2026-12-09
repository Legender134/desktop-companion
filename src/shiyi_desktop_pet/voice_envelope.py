"""Lightweight WAV speech-activity envelope for natural lip-sync pacing."""

from __future__ import annotations

import array
from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import dataclass
from functools import lru_cache
import math
from pathlib import Path
import sys
import wave

from .hd_pack_service import PackFileAccess


_BUCKET_MS = 25
_BRIDGE_SILENCE_BUCKETS = 6  # <= 150ms inter-syllable consonant gaps stay continuous
_OPEN_PEAK_RATIO = 0.045
_CLOSE_PEAK_RATIO = 0.025
_MIN_OPEN_RMS = 0.008
_MIN_CLOSE_RMS = 0.004
_worker = ThreadPoolExecutor(max_workers=1, thread_name_prefix="speech-envelope")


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
        if idx >= len(self.active):
            return False, self.cumulative_active_ms[-1]
        is_active = self.active[idx]
        within = clamped - idx * self.bucket_ms if is_active else 0
        base = self.cumulative_active_ms[idx]
        return is_active, base + within


def load_speech_envelope(path: Path) -> SpeechEnvelope:
    """Return a cached speech-activity envelope for a WAV voice clip."""
    try:
        stat = path.stat()
        return _cached_speech_envelope(str(path), stat.st_mtime_ns, stat.st_size)
    except (OSError, wave.Error, EOFError):
        return SpeechEnvelope.make_continuous()


def request_speech_envelope(path: Path) -> Future[SpeechEnvelope]:
    return _worker.submit(load_speech_envelope, path)


@lru_cache(maxsize=128)
def _cached_speech_envelope(path_str: str, _mtime_ns: int, _size: int) -> SpeechEnvelope:
    with PackFileAccess.reading(), wave.open(path_str, "rb") as stream:
        channels = stream.getnchannels()
        sampwidth = stream.getsampwidth()
        framerate = stream.getframerate()
        nframes = stream.getnframes()
        if channels <= 0 or framerate <= 0 or nframes <= 0 or sampwidth not in {1, 2}:
            return SpeechEnvelope.make_continuous()
        raw = stream.readframes(nframes)

    bucket_frames = max(1, (framerate * _BUCKET_MS) // 1000)
    rms_values: list[float] = []
    if sampwidth == 2:
        samples = array.array("h")
        samples.frombytes(raw)
        if sys.byteorder != "little":
            samples.byteswap()
        scale = 32768.0
    else:
        raw_bytes = memoryview(raw)
        samples = array.array("h", ((b - 128) << 8 for b in raw_bytes))
        scale = 32768.0

    step = bucket_frames * channels
    total_samples = len(samples)
    for start in range(0, total_samples, step):
        chunk = samples[start : start + step]
        if not chunk:
            break
        energy = 0.0
        for value in chunk:
            norm = value / scale
            energy += norm * norm
        rms_values.append(math.sqrt(energy / len(chunk)))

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

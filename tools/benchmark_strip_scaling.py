"""A/B the safe strided scaler on the first eight real ringInferno UHD WebP strips."""

import argparse
import json
from pathlib import Path
from statistics import median
from threading import Event, Thread
from time import perf_counter_ns, sleep
from types import SimpleNamespace
from zipfile import ZipFile

from PySide6.QtGui import QImage

from shiyi_desktop_pet._animation_atlas import _AtlasCache
from shiyi_desktop_pet._qt_image_workers import image_operations, verify_native_image_operations


def _timed(callback):
    start = perf_counter_ns()
    result = callback()
    return result, (perf_counter_ns() - start) / 1e6


def _probe(callback):
    """Count Python progress during native operations, separately from the timing run."""
    stop = Event()
    samples = []

    def probe():
        while not stop.is_set():
            samples.append(perf_counter_ns())
            sleep(0.0005)

    thread = Thread(target=probe)
    thread.start()
    try:
        begin = perf_counter_ns()
        callback()
        end = perf_counter_ns()
    finally:
        stop.set()
        thread.join()
    stamps = [begin, *(stamp for stamp in samples if begin < stamp < end), end]
    return len(stamps) - 2, max(b - a for a, b in zip(stamps, stamps[1:])) / 1e6


def benchmark(archive: Path) -> dict:
    if not verify_native_image_operations():
        raise RuntimeError("The pinned Qt native bridge is required for this benchmark")
    atlas = SimpleNamespace(cell_width=2560, cell_height=1440)
    ops = image_operations
    exact = 0
    results = {name: [] for name in ("ordinary", "padded")}

    def scale(image):
        return [_AtlasCache.scale_strip_cell(image, atlas, 0, col, 2240, 1260) for col in range(6)]

    def prepare(raw, padded):
        if padded:
            return ops.padded_strip(raw)
        ops.premultiply(raw)
        return raw

    with ZipFile(archive) as source:
        for row in range(8):
            encoded = source.read(f"wide_ring_inferno_r{row:03}.webp")
            cells = {}
            for padded in (bool(row % 2), not bool(row % 2)):
                raw = QImage.fromData(encoded)
                if raw.size().toTuple() != (15360, 1440):
                    raise ValueError("Expected six 2560 x 1440 cells per strip")
                image, prep_ms = _timed(lambda: prepare(raw, padded))
                if image is None or len(ops.strip_bits(image)) != (1440 + padded) * image.bytesPerLine():
                    raise ValueError("Unexpected strip backing store")
                cells[padded], scale_ms = _timed(lambda: scale(image))
                if any(cell.size().toTuple() != (2240, 1260) for cell in cells[padded]):
                    raise ValueError("Scaler failed to produce target size")
                probes, gap_ms = _probe(lambda: scale(image))
                probe_raw = QImage.fromData(encoded)
                prep_probes, prep_gap = _probe(lambda: prepare(probe_raw, padded))
                results["padded" if padded else "ordinary"].append(
                    (prep_ms, scale_ms, probes, gap_ms, prep_probes, prep_gap)
                )
                del probe_raw
                del image, raw
            exact += sum(a == b for a, b in zip(cells[False], cells[True], strict=True))
            del cells
    if exact != 48:
        raise ValueError(f"Only {exact}/48 cells matched")
    summary = {"exact": exact, "compared": 48}
    for name, runs in results.items():
        prep, scaling, probes, gaps, prep_probes, prep_gaps = zip(*runs, strict=True)
        summary[name] = {
            "median_prepare_ms": median(prep),
            "median_scale_ms": median(scaling),
            "median_prepare_plus_scale_ms": median(run[0] + run[1] for run in runs),
            "median_python_samples_during_scale": median(probes),
            "median_largest_python_gap_ms": median(gaps),
            "max_python_gap_ms": max(gaps),
            "median_python_samples_during_prepare": median(prep_probes),
            "median_largest_python_gap_during_prepare_ms": median(prep_gaps),
        }
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("archive", type=Path)
    print(json.dumps(benchmark(parser.parse_args().archive), indent=2))

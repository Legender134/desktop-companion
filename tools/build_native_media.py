"""Build the optional Windows x64 WebP and D3D11 workers with Zig 0.14.1.

Run from a checkout with a local Zig toolchain, or use
uv run --no-project --with ziglang==0.14.1 python tools/build_native_media.py
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from importlib.util import find_spec
import os
from pathlib import Path
import re
import shutil
import subprocess
import tarfile
from tempfile import TemporaryDirectory
from urllib.request import urlopen


ROOT = Path(__file__).resolve().parents[1]
SOURCE = "libwebp-1.6.0"
URL = f"https://storage.googleapis.com/downloads.webmproject.org/releases/webp/{SOURCE}.tar.gz"
SHA256 = "e4ab7009bf0629fd11982d4c2aa83964cf244cffba7347ecd39019a9e38c4564"
PACKAGE = ROOT / "src/shiyi_desktop_pet"
TARGET = ["cc", "-target", "x86_64-windows-gnu", "-mcpu=baseline", "-O3", "-s", "-DNDEBUG"]


def _sources(root: Path) -> list[Path]:
    """Use only the decoder's object lists from the pinned upstream makefile."""
    makefile = (root / "makefile.unix").read_text(encoding="utf-8")
    files = []
    for group in ("DEC_OBJS", "DSP_DEC_OBJS", "UTILS_DEC_OBJS"):
        block = makefile.split(f"\n{group} =", 1)[1].split("\n\n", 1)[0]
        for name in re.findall(r"(src/[\w/]+)\.o\b", block):
            if name == "src/dec/io_dec":
                # Compiled inside webp_decoder.c with Qt-compatible alpha emission.
                continue
            if not any(arch in name for arch in ("mips", "neon", "msa")):
                files.append(root / f"{name}.c")
    return [*files, root / "src/dsp/lossless_avx2.c", ROOT / "tools/webp_decoder.c"]


def _build_webp(zig: str, archive: Path, work: Path) -> None:
    if hashlib.sha256(archive.read_bytes()).hexdigest() != SHA256:
        raise ValueError(f"Unexpected SHA-256 for {SOURCE}.tar.gz")
    with tarfile.open(archive) as upstream:
        upstream.extractall(work, filter="data")
    root = work / SOURCE
    common = [
        zig, *TARGET,
        "-DWEBP_USE_THREAD", "-DWEBP_HAVE_SSE41", "-DWEBP_HAVE_AVX2", "-I", str(root),
    ]

    def compile_object(source: Path) -> Path:
        # Only libwebp's runtime-dispatched translation units may use newer instructions.
        flags = []
        if source.stem.endswith("_sse41"):
            flags.append("-msse4.1")
        elif source.stem.endswith("_avx2"):
            flags.append("-mavx2")
        obj = work / f"{source.stem}.obj"
        subprocess.run([*common, *flags, "-c", source, "-o", obj], cwd=work, check=True)
        return obj

    with ThreadPoolExecutor(max_workers=4) as pool:
        objects = list(pool.map(compile_object, _sources(root)))
    dll = work / "dc_webp.dll"
    subprocess.run([*common, "-shared", *objects, "-o", dll], cwd=work, check=True)
    output = PACKAGE / "_native_webp"
    output.mkdir(exist_ok=True)
    for notice in ("COPYING", "PATENTS"):
        shutil.copyfile(root / notice, output / notice)
    os.replace(dll, output / dll.name)
    print(output / dll.name)


def _build_video(zig: str, work: Path) -> None:
    dll = work / "dc_draw.dll"
    subprocess.run(
        [zig, *TARGET, "-Wall", "-Wextra", "-Werror", "-shared", ROOT / "tools/d3d11_video.c", "-o", dll],
        cwd=work, check=True,
    )
    output = PACKAGE / "_native_d3d11"
    output.mkdir(exist_ok=True)
    os.replace(dll, output / dll.name)
    print(output / dll.name)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--zig", type=Path, help="Path to Zig 0.14.1 (zig.exe).")
    parser.add_argument("--archive", type=Path, help="Use a local libwebp-1.6.0.tar.gz for offline builds.")
    args = parser.parse_args()
    compiler = args.zig
    if compiler is None:
        package = find_spec("ziglang")
        if package is not None and package.origin:
            compiler = Path(package.origin).with_name("zig.exe")
        elif path := shutil.which("zig"):
            compiler = Path(path)
    if compiler is None:
        parser.error("Supply --zig or run with the ziglang package.")
    zig = str(compiler.resolve(strict=True))
    if subprocess.check_output([zig, "version"], text=True).strip() != "0.14.1":
        parser.error("The supported Zig version is 0.14.1.")
    build = ROOT / "build"
    build.mkdir(exist_ok=True)
    with TemporaryDirectory(prefix="native-media-", dir=build) as directory:
        work = Path(directory)
        archive = args.archive
        if archive is None:
            archive = work / f"{SOURCE}.tar.gz"
            with urlopen(URL, timeout=90) as response, archive.open("wb") as out:
                shutil.copyfileobj(response, out)
        _build_webp(zig, archive, work)
        _build_video(zig, work)


if __name__ == "__main__":
    main()

from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PureWindowsPath

import pytest

from .support import LOCK_PATH, MEDIA_LOCK, REPO_ROOT, WINDOWS_ABSOLUTE, iter_values

MEDIA_INPUT = REPO_ROOT / "requirements" / "pet-media.in"


SHA256 = re.compile(r"^[0-9a-f]{64}$")


PINNED_REQUIREMENT = re.compile(
    r"^[^\s#][^\s]*==[^\s\\]+(?:\s*;[^\n]*)?\s*\\?$"
)


SHA256_HASH_OPTION = re.compile(r"^\s+--hash=sha256:[0-9a-f]{64}(?:\s*\\)?\s*$")


def pinned_requirement_blocks(locked: str) -> list[list[str]]:
    blocks: list[list[str]] = []
    current: list[str] | None = None

    for line in locked.splitlines():
        if PINNED_REQUIREMENT.fullmatch(line):
            if current is not None:
                blocks.append(current)
            current = [line]
        elif current is not None and line[:1].isspace():
            current.append(line)
        elif line.strip() and not line.lstrip().startswith("#"):
            if current is not None:
                blocks.append(current)
            current = None

    if current is not None:
        blocks.append(current)

    return blocks


def test_pet_toolchain_lock_has_exact_assets() -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    manifest_without_task2_extensions = json.loads(json.dumps(manifest))
    del manifest_without_task2_extensions["pythonRuntime"]
    for tool_name in ("ffmpeg", "imagemagick", "libwebp", "rife"):
        del manifest_without_task2_extensions["tools"][tool_name]["installedFiles"]

    assert manifest["schemaVersion"] == 1
    assert manifest["platform"] == "windows-x64"
    assert set(manifest["tools"]) == {"ffmpeg", "imagemagick", "libwebp", "rife"}
    assert set(manifest["models"]) == {"isnet-anime", "u2net_human_seg"}
    assert manifest["tools"]["ffmpeg"]["version"] == "9.0.1"
    assert manifest["tools"]["imagemagick"]["version"] == "7.1.2-29"
    assert manifest["tools"]["libwebp"]["version"] == "1.6.0"
    assert manifest["tools"]["rife"]["version"] == "20221029"

    for group in ("tools", "models"):
        for item in manifest[group].values():
            assert item["url"].startswith("https://")
            assert item["size"] > 0
            assert SHA256.fullmatch(item["sha256"])
            assert not WINDOWS_ABSOLUTE.match(item["entrypoint"])
            assert ".." not in PureWindowsPath(item["entrypoint"]).parts

    assert manifest_without_task2_extensions == {
        "schemaVersion": 1,
        "platform": "windows-x64",
        "python": "3.12",
        "extractor": {
            "version": "26.02",
            "sourcePage": "https://www.7-zip.org/download.html",
            "url": "https://github.com/ip7z/7zip/releases/download/26.02/7zr.exe",
            "size": 602112,
            "sha256": "56b8cc9f4971cef253644fafe54063ed7fdca551d4dee0f8c6baa81b855acd72",
            "entrypoint": "7zr.exe",
            "versionRegex": r"^7-Zip \(r\) 26\.02 \(x86\) : Igor Pavlov : Public domain : 2026-06-25$",
            "authenticode": {"required": False, "publishers": []},
        },
        "tools": {
            "ffmpeg": {
                "version": "9.0.1",
                "sourcePage": "https://www.gyan.dev/ffmpeg/builds/",
                "url": "https://www.gyan.dev/ffmpeg/builds/packages/ffmpeg-9.0.1-essentials_build.7z",
                "size": 34372199,
                "sha256": "49a73bdf0850092a252ac4641d922f3048d63ed113e196cc65ce1e4f7fb33e85",
                "entrypoint": "bin/ffmpeg.exe",
                "versionRegex": r"^ffmpeg version 9\.0\.1(?:[-\s]|$)",
                "authenticode": {"required": False, "publishers": []},
                "probeEntrypoint": "bin/ffprobe.exe",
            },
            "imagemagick": {
                "version": "7.1.2-29",
                "sourcePage": "https://imagemagick.org/download/",
                "url": "https://github.com/ImageMagick/ImageMagick/releases/download/7.1.2-29/ImageMagick-7.1.2-29-portable-Q16-x64.7z",
                "size": 11682401,
                "sha256": "4715072c158c46bbdc3e6971817e92ed43fca7c93142cad142ee42c603baaac1",
                "entrypoint": "magick.exe",
                "versionRegex": r"^Version: ImageMagick 7\.1\.2-29 Q16 x64\b",
                "authenticode": {
                    "required": True,
                    "publishers": [
                        "CN=ImageMagick Studio LLC, O=ImageMagick Studio LLC, L=Landenberg, S=Pennsylvania, C=US"
                    ],
                },
            },
            "libwebp": {
                "version": "1.6.0",
                "sourcePage": "https://developers.google.com/speed/webp/download",
                "url": "https://storage.googleapis.com/downloads.webmproject.org/releases/webp/libwebp-1.6.0-windows-x64.zip",
                "size": 4106264,
                "sha256": "48886f506b21f62e4661f0f4cbfca19800897c385128e8902542d29a950c93f1",
                "entrypoint": "bin/cwebp.exe",
                "versionRegex": r"^1\.6\.0(?:\s|$)",
                "authenticode": {"required": False, "publishers": []},
            },
            "rife": {
                "version": "20221029",
                "sourcePage": "https://github.com/nihui/rife-ncnn-vulkan/releases/tag/20221029",
                "url": "https://github.com/nihui/rife-ncnn-vulkan/releases/download/20221029/rife-ncnn-vulkan-20221029-windows.zip",
                "size": 431540241,
                "sha256": "d8e4d772d26cd8006ef0ad0bc82eb191b53c68677d1ae2f42506d74cbbbea606",
                "entrypoint": "rife-ncnn-vulkan.exe",
                "usageRegex": r"(?m)^Usage: rife-ncnn-vulkan -0 infile -1 infile1 -o outfile \[options\]\.\.\.$",
                "modelDirectory": "rife-anime",
                "authenticode": {"required": False, "publishers": []},
            },
        },
        "models": {
            "isnet-anime": {
                "version": "rembg-v0.0.0",
                "sourcePage": "https://github.com/danielgatis/rembg/releases/tag/v0.0.0",
                "url": "https://github.com/danielgatis/rembg/releases/download/v0.0.0/isnet-anime.onnx",
                "size": 176069933,
                "sha256": "f15622d853e8260172812b657053460e20806f04b9e05147d49af7bed31a6e99",
                "entrypoint": "models/isnet-anime.onnx",
                "modelName": "isnet-anime",
            },
            "u2net_human_seg": {
                "version": "rembg-v0.0.0",
                "sourcePage": "https://github.com/danielgatis/rembg/releases/tag/v0.0.0",
                "url": "https://github.com/danielgatis/rembg/releases/download/v0.0.0/u2net_human_seg.onnx",
                "size": 175997641,
                "sha256": "01eb6a29a5c4d8edb30b56adad9bb3a2a0535338e480724a213e0acfd2d1c73c",
                "entrypoint": "models/u2net_human_seg.onnx",
                "modelName": "u2net_human_seg",
            },
        },
    }


def test_pet_toolchain_lock_requires_safe_extractor_bootstrap() -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    extractor = manifest["extractor"]

    assert set(extractor) == {
        "version",
        "sourcePage",
        "url",
        "size",
        "sha256",
        "entrypoint",
        "versionRegex",
        "authenticode",
    }
    assert extractor["version"] == "26.02"
    assert extractor["sourcePage"] == "https://www.7-zip.org/download.html"
    assert (
        extractor["url"]
        == "https://github.com/ip7z/7zip/releases/download/26.02/7zr.exe"
    )
    assert extractor["size"] > 0
    assert SHA256.fullmatch(extractor["sha256"])
    assert extractor["entrypoint"] == "7zr.exe"
    assert not WINDOWS_ABSOLUTE.match(extractor["entrypoint"])
    assert ".." not in PureWindowsPath(extractor["entrypoint"]).parts
    assert re.fullmatch(
        extractor["versionRegex"],
        "7-Zip (r) 26.02 (x86) : Igor Pavlov : Public domain : 2026-06-25",
    )
    assert extractor["authenticode"] == {"required": False, "publishers": []}


def test_pet_toolchain_lock_requires_trusted_python_runtime() -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    runtime = manifest["pythonRuntime"]

    assert runtime == {
        "executable": "python.exe",
        "versionRegex": r"^Python 3\.12\.\d+$",
        "authenticode": {
            "required": True,
            "publishers": [
                "CN=Python Software Foundation, O=Python Software Foundation, L=Beaverton, S=Oregon, C=US"
            ],
        },
    }
    assert not WINDOWS_ABSOLUTE.match(runtime["executable"])
    assert not PureWindowsPath(runtime["executable"]).is_absolute()
    assert ".." not in PureWindowsPath(runtime["executable"]).parts
    for value in iter_values(runtime):
        if isinstance(value, str):
            assert "admin" not in value.casefold()
            assert not WINDOWS_ABSOLUTE.match(value)
            assert not PureWindowsPath(value).is_absolute()


def canonical_installed_files_sha256(installed_files: dict[str, object]) -> str:
    payload = json.dumps(
        installed_files,
        ensure_ascii=True,
        separators=(",", ":"),
        sort_keys=True,
    ).encode("utf-8")
    return hashlib.sha256(payload).hexdigest()


def test_pet_toolchain_lock_has_complete_installed_file_inventories() -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    expected_counts = {
        "ffmpeg": 45,
        "imagemagick": 23,
        "libwebp": 26,
        "rife": 62,
    }
    expected_inventory_digests = {
        "ffmpeg": "d93a17adef4d9e7311c65d87035338259db0cc0301448e02264eaefb01cbd262",
        "imagemagick": "ba50cc8d4518892351a3f1cda9fe5db2c8e5c09be4def7c0236ff6a212c12074",
        "libwebp": "daf4d6dee7e40ed80e8c0507317e570cb9bc07455b9f39ac415a1641c7e28ee1",
        "rife": "2de9376d41785761596a41bb579d04e5ed88189198b5d97e5321cfab05881e9f",
    }
    expected_critical_files = {
        "ffmpeg": {
            "bin/ffmpeg.exe": {
                "size": 102856192,
                "sha256": "72a489eccd008c2ec2c0a5856c5c75bc3d8bbfa90166c4566865c246445e6aa3",
            },
            "bin/ffprobe.exe": {
                "size": 102652416,
                "sha256": "19202b23c0043f15ad1b7bce2344f406fd52bd6efd8f995ce02e7392a1cec52f",
            },
        },
        "imagemagick": {
            "magick.exe": {
                "size": 31153328,
                "sha256": "7e93f2c502c888569e2cf27e049e39d204a8bbd36a958419af7fce5450776f41",
            },
            "policy.xml": {
                "size": 8836,
                "sha256": "caa8dab971a9eafc2a592d5803595827dec0b99d8bf34c1e9b1c993fe69d7048",
            },
        },
        "libwebp": {
            "bin/cwebp.exe": {
                "size": 753664,
                "sha256": "6a2f5cb5dce71366353ab1d9caf9c636e039f25703acfce1c148eed346f2f72a",
            },
            "bin/freeglut.dll": {
                "size": 229376,
                "sha256": "cf62555f14d64fac1d650e1a24c86465b70ca410c3d6942fce2e6f25672490c7",
            },
        },
        "rife": {
            "rife-ncnn-vulkan.exe": {
                "size": 6974464,
                "sha256": "4b970319db2814c82b15fceed8193151560a676a9eb63f20d4877be77b98f44f",
            },
            "rife-anime/flownet.bin": {
                "size": 26885536,
                "sha256": "ab459482f6c20294c40e94c802d09be34f5dc246576499acfd2d49c03b6cea9a",
            },
        },
    }

    for tool_name in ("ffmpeg", "imagemagick", "libwebp", "rife"):
        tool = manifest["tools"][tool_name]
        installed_files = tool["installedFiles"]

        assert installed_files
        assert len(installed_files) == expected_counts[tool_name]
        assert (
            canonical_installed_files_sha256(installed_files)
            == expected_inventory_digests[tool_name]
        )
        assert len(installed_files) == len(
            {path.casefold() for path in installed_files}
        )
        for relative_path, record in installed_files.items():
            assert "\\" not in relative_path
            assert not relative_path.startswith("/")
            assert not PureWindowsPath(relative_path).drive
            assert all(part not in {"", ".", ".."} for part in relative_path.split("/"))
            assert set(record) == {"size", "sha256"}
            assert record["size"] > 0
            assert SHA256.fullmatch(record["sha256"])

        assert tool["entrypoint"] in installed_files
        if "probeEntrypoint" in tool:
            assert tool["probeEntrypoint"] in installed_files
        assert {
            path: installed_files[path]
            for path in expected_critical_files[tool_name]
        } == expected_critical_files[tool_name]


def test_media_requirements_are_directly_pinned_and_fully_hashed() -> None:
    direct = MEDIA_INPUT.read_text(encoding="utf-8").splitlines()
    assert direct == [
        "rembg==2.0.77",
        "onnxruntime==1.27.0",
        "Pillow==12.3.0",
        "numpy==2.4.6",
        "opencv-python-headless==4.13.0.92",
    ]

    locked = MEDIA_LOCK.read_text(encoding="utf-8")
    for requirement in direct:
        assert requirement.casefold() in locked.casefold()
    assert "--hash=sha256:" in locked
    assert "--only-binary" not in locked

    blocks = pinned_requirement_blocks(locked)
    assert blocks
    for block in blocks:
        requirement = block[0].rstrip(" \\")
        assert any(SHA256_HASH_OPTION.fullmatch(line) for line in block), (
            f"Missing SHA-256 hash for requirement block {requirement!r}"
        )


def test_media_requirements_reject_an_unhashed_transitive_block(monkeypatch) -> None:
    incomplete_lock = """\
rembg==2.0.77 \\
    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
onnxruntime==1.27.0 \\
    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
Pillow==12.3.0 \\
    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
numpy==2.4.6 \\
    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
opencv-python-headless==4.13.0.92 \\
    --hash=sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
transitive-package==1.2.3
    # via rembg
"""
    original_read_text = Path.read_text

    def fake_read_text(path: Path, *args: object, **kwargs: object) -> str:
        if path == MEDIA_LOCK:
            return incomplete_lock
        return original_read_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "read_text", fake_read_text)

    with pytest.raises(
        AssertionError,
        match=r"Missing SHA-256 hash for requirement block 'transitive-package==1\.2\.3'",
    ):
        test_media_requirements_are_directly_pinned_and_fully_hashed()

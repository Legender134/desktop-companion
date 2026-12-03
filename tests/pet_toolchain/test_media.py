from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

import pytest

from .support import REPO_ROOT, create_windows_junction

MEDIA_VERIFY = REPO_ROOT / "tools" / "verify_pet_media.py"


def media_smoke_arguments(
    *,
    models_root: Path,
    ffmpeg: Path,
    ffprobe: Path,
    magick: Path,
    cwebp: Path,
    rife: Path | None = None,
    rife_model: Path | None = None,
    work_dir: Path,
    result_json: Path,
    numba_cache_dir: Path | None = None,
) -> list[str]:
    if rife is None:
        rife = cwebp.with_name("rife.exe")
    if rife_model is None:
        rife_model = cwebp.parent / "rife-anime"
    arguments = [
        "--models-root",
        str(models_root),
        "--ffmpeg",
        str(ffmpeg),
        "--ffprobe",
        str(ffprobe),
        "--magick",
        str(magick),
        "--cwebp",
        str(cwebp),
        "--rife",
        str(rife),
        "--rife-model",
        str(rife_model),
        "--work-dir",
        str(work_dir),
        "--result-json",
        str(result_json),
    ]
    if numba_cache_dir is not None:
        arguments.extend(["--numba-cache-dir", str(numba_cache_dir)])
    return arguments


def load_media_smoke_module() -> object:
    spec = importlib.util.spec_from_file_location("pet_media_smoke_contract", MEDIA_VERIFY)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    try:
        spec.loader.exec_module(module)
    finally:
        sys.modules.pop(spec.name, None)
    return module


def prepare_media_smoke_paths(tmp_path: Path) -> dict[str, Path]:
    models_root = tmp_path / "models"
    work_dir = tmp_path / "work"
    models_root.mkdir()
    for model_name in ("isnet-anime", "u2net_human_seg"):
        (models_root / f"{model_name}.onnx").write_bytes(b"fake-model")
    paths = {
        "models_root": models_root,
        "work_dir": work_dir,
        "result_json": work_dir / "result.json",
    }
    for tool_name in ("ffmpeg", "ffprobe", "magick", "cwebp"):
        tool_path = tmp_path / f"{tool_name}.exe"
        tool_path.write_bytes(b"fake-tool")
        paths[tool_name] = tool_path
    rife_path = tmp_path / "rife.exe"
    rife_path.write_bytes(b"fake-rife")
    rife_model = tmp_path / "rife-anime"
    rife_model.mkdir()
    (rife_model / "flownet.bin").write_bytes(b"fake-rife-model")
    paths["rife"] = rife_path
    paths["rife_model"] = rife_model
    return paths


def configure_fake_media_runtime(
    module: object,
    monkeypatch: pytest.MonkeyPatch,
    command_log: list[list[str]],
    *,
    fail_cwebp: bool = False,
    one_frame_preview: bool = False,
    opaque_cutouts: bool = False,
    soft_cutouts: bool = False,
    include_ffprobe_format_duration: bool = True,
    duplicate_ffprobe_stream: bool = False,
    expected_numba_cache: Path | None = None,
    ffprobe_timestamps: tuple[str, ...] = (
        "0.000000",
        "0.100000",
        "0.200000",
        "0.300000",
    ),
) -> list[tuple[str, str]]:
    from PIL import Image, ImageDraw

    rembg_calls: list[tuple[str, str]] = []

    class FakeCv2:
        IMREAD_UNCHANGED = -1

        def imread(self, path: str, mode: int) -> object:
            assert Path(path).is_file()
            assert mode == self.IMREAD_UNCHANGED
            return type("FakeImage", (), {"shape": (256, 256, 4)})()

        @staticmethod
        def split(image: object) -> tuple[object, object, object, object]:
            assert image is not None
            return object(), object(), object(), object()

        @staticmethod
        def findNonZero(alpha: object) -> object:
            assert alpha is not None
            return object()

        @staticmethod
        def boundingRect(points: object) -> tuple[int, int, int, int]:
            assert points is not None
            return (0, 0, 256, 256)

    def fake_new_session(model_name: str) -> str:
        if expected_numba_cache is not None:
            assert os.environ.get("NUMBA_CACHE_DIR") == str(expected_numba_cache)
        rembg_calls.append(("new_session", model_name))
        return model_name

    def fake_remove(image: object, *, session: str) -> object:
        rembg_calls.append(("remove", session))
        output = image.copy()
        alpha = Image.new("L", output.size, 255 if opaque_cutouts else (15 if soft_cutouts else 0))
        if not opaque_cutouts:
            ImageDraw.Draw(alpha).ellipse((48, 24, 208, 240), fill=180 if soft_cutouts else 255)
        output.putalpha(alpha)
        return output

    def fake_run(
        arguments: list[str], *args: object, **kwargs: object
    ) -> subprocess.CompletedProcess[str]:
        command_log.append(arguments)
        executable = Path(arguments[0]).name.casefold()
        if executable == "cwebp.exe" and fail_cwebp:
            return subprocess.CompletedProcess(arguments, 7, "", "forced cwebp failure")
        if len(arguments) == 2 and arguments[1] == "-version":
            versions = {
                "ffmpeg.exe": "ffmpeg version 9.0.1",
                "ffprobe.exe": "ffprobe version 9.0.1",
                "magick.exe": "Version: ImageMagick 7.1.2-29 Q16 x64",
                "cwebp.exe": "1.6.0",
            }
            return subprocess.CompletedProcess(arguments, 0, versions[executable], "")
        if executable == "magick.exe":
            assert arguments[1:4] == [
                "identify",
                "-format",
                "%w|%h|%[channels]|%[opaque]",
            ]
            return subprocess.CompletedProcess(
                arguments, 0, "256|256|srgba 4.0|False", ""
            )
        if executable == "cwebp.exe":
            source = Path(arguments[arguments.index("-exact") + 1])
            destination = Path(arguments[arguments.index("-o") + 1])
            with Image.open(source) as cutout:
                cutout.save(destination, format="WEBP", lossless=True, exact=True)
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if executable == "rife.exe":
            first = Path(arguments[arguments.index("-0") + 1])
            second = Path(arguments[arguments.index("-1") + 1])
            destination = Path(arguments[arguments.index("-o") + 1])
            model = Path(arguments[arguments.index("-m") + 1])
            assert model == Path(arguments[0]).parent / "rife-anime"
            with Image.open(first) as first_image, Image.open(second) as second_image:
                blended = Image.blend(
                    first_image.convert("RGB"), second_image.convert("RGB"), 0.5
                )
                blended.save(destination, format="PNG")
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if executable == "ffmpeg.exe":
            source = Path(arguments[arguments.index("-i") + 1])
            destination = Path(arguments[-1])
            if "-framerate" in arguments:
                frames = []
                for frame_number in range(1, 5):
                    with Image.open(Path(str(source).replace("%02d", f"{frame_number:02d}"))) as frame:
                        frames.append(frame.convert("RGBA"))
                if one_frame_preview:
                    frames = frames[:1]
                frames[0].save(
                    destination,
                    format="WEBP",
                    lossless=True,
                    exact=True,
                    save_all=True,
                    append_images=frames[1:],
                    duration=100,
                    loop=0,
                )
            else:
                with Image.open(source) as preview:
                    for frame_number in range(1, 5):
                        extracted = preview.convert("RGBA")
                        extracted.putpixel((frame_number - 1, 0), (frame_number * 40, 0, 0, 255))
                        extracted.save(
                            Path(str(destination).replace("%02d", f"{frame_number:02d}")),
                            format="PNG",
                        )
            return subprocess.CompletedProcess(arguments, 0, "", "")
        if executable == "ffprobe.exe":
            timestamps = ffprobe_timestamps[:1] if one_frame_preview else ffprobe_timestamps
            format_payload = {}
            if include_ffprobe_format_duration:
                format_payload["duration"] = "0.1" if one_frame_preview else "0.4"
            stream_payload = {
                "codec_type": "video",
                "width": 256,
                "height": 256,
                "nb_read_frames": "1" if one_frame_preview else "4",
            }
            payload = {
                "programs": [],
                "stream_groups": [],
                "frames": [
                    {"best_effort_timestamp_time": timestamp}
                    for timestamp in timestamps
                ],
                "streams": [stream_payload, *([stream_payload.copy()] if duplicate_ffprobe_stream else [])],
                "format": format_payload,
            }
            return subprocess.CompletedProcess(arguments, 0, json.dumps(payload), "")
        raise AssertionError(f"Unexpected external command: {arguments!r}")

    def fake_load_dependencies() -> tuple[object, object, object, object, object]:
        if expected_numba_cache is not None:
            assert os.environ.get("NUMBA_CACHE_DIR") == str(expected_numba_cache)
        return Image, ImageDraw, FakeCv2(), fake_new_session, fake_remove

    monkeypatch.setattr(module, "load_dependencies", fake_load_dependencies)
    monkeypatch.setattr(module, "run_external", fake_run)
    return rembg_calls


def test_verify_identify_accepts_locked_srgba_output_and_uses_delimited_argv(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    magick = tmp_path / "locked-magick.exe"
    cutout = tmp_path / "cutout.png"
    observed: dict[str, object] = {}

    class IdentifyProcess:
        returncode = 0

        @staticmethod
        def communicate(*, timeout: int) -> tuple[str, str]:
            assert timeout == module.COMMAND_TIMEOUT_SECONDS
            return "256|256|srgba 4.0|False", ""

    def fake_popen(arguments: list[str], **kwargs: object) -> IdentifyProcess:
        observed["arguments"] = arguments
        observed["kwargs"] = kwargs
        return IdentifyProcess()

    monkeypatch.setattr(module.subprocess, "Popen", fake_popen)

    module.verify_identify(magick, cutout)

    assert observed["arguments"] == [
        str(magick),
        "identify",
        "-format",
        "%w|%h|%[channels]|%[opaque]",
        str(cutout),
    ]
    assert observed["kwargs"] == {
        "shell": False,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
        "stdout": subprocess.PIPE,
        "stderr": subprocess.PIPE,
        "creationflags": getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    }


@pytest.mark.parametrize(
    "stdout",
    [
        "256|256|rgba 4.0|false",
        "256|256|srgba 4.0|false",
        "256|256|graya 2.0|false",
        "256|256|cmyka 5.0|false",
        " 256 | 256 | srgba 4.0 | FALSE \n",
    ],
    ids=("rgba", "locked-srgba", "graya", "cmyka", "padded-locked-srgba"),
)
def test_verify_identify_accepts_vetted_alpha_channel_fields(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    module = load_media_smoke_module()

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, stdout, "")

    monkeypatch.setattr(module, "run_external", fake_run)

    module.verify_identify(tmp_path / "locked-magick.exe", tmp_path / "cutout.png")


def test_verify_identify_rejects_gray_channels_without_alpha(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, "256|256|gray 1.0|False", "")

    monkeypatch.setattr(module, "run_external", fake_run)

    with pytest.raises(module.VerificationError, match="preserve cutout alpha"):
        module.verify_identify(tmp_path / "locked-magick.exe", tmp_path / "cutout.png")


@pytest.mark.parametrize(
    "stdout",
    [
        "255|256|srgba 4.0|False",
        "256|255|srgba 4.0|False",
        "256|256|srgb 3.0|False",
        "256|256|srgba 4.0|True",
        "256|256|srgba 4.0",
        "256|256|srgba 4.0|False|unexpected",
        "256||srgba 4.0|False",
        "",
    ],
    ids=(
        "wrong-width",
        "wrong-height",
        "missing-alpha",
        "opaque",
        "missing-field",
        "extra-field",
        "empty-field",
        "empty-output",
    ),
)
def test_verify_identify_rejects_invalid_delimited_metadata(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, stdout: str
) -> None:
    module = load_media_smoke_module()

    def fake_run(arguments: list[str]) -> subprocess.CompletedProcess[str]:
        return subprocess.CompletedProcess(arguments, 0, stdout, "")

    monkeypatch.setattr(module, "run_external", fake_run)

    with pytest.raises(module.VerificationError):
        module.verify_identify(tmp_path / "locked-magick.exe", tmp_path / "cutout.png")


def test_media_source_is_an_opaque_high_contrast_portrait_on_a_near_white_background() -> None:
    from PIL import Image, ImageDraw

    module = load_media_smoke_module()

    source = module.make_source_image(Image, ImageDraw)

    assert source.mode == "RGBA"
    assert source.size == (module.IMAGE_SIZE, module.IMAGE_SIZE)
    assert source.getchannel("A").getextrema() == (255, 255)
    assert all(channel >= 235 for channel in source.getpixel((0, 0))[:3])
    assert min(source.getpixel((128, 35))[:3]) <= 64


def test_raw_model_alpha_rejects_an_isnet_like_low_confidence_mask_from_the_legacy_transparent_source() -> None:
    from PIL import Image, ImageDraw

    module = load_media_smoke_module()
    legacy_source = Image.new("RGBA", (module.IMAGE_SIZE, module.IMAGE_SIZE), (30, 42, 84, 0))
    legacy_draw = ImageDraw.Draw(legacy_source)
    legacy_draw.ellipse((44, 24, 212, 236), fill=(250, 210, 158, 255))
    legacy_cutout = legacy_source.copy()
    low_confidence_alpha = Image.new("L", legacy_cutout.size, 0)
    ImageDraw.Draw(low_confidence_alpha).ellipse((44, 24, 212, 236), fill=55)
    legacy_cutout.putalpha(low_confidence_alpha)

    with pytest.raises(module.VerificationError, match="high-alpha foreground"):
        module.validate_and_normalize_model_alpha(legacy_cutout)


def test_raw_model_alpha_normalizes_a_soft_meaningful_mask_to_exact_binary_endpoints() -> None:
    from PIL import Image

    module = load_media_smoke_module()
    soft_cutout = Image.new(
        "RGBA", (module.IMAGE_SIZE, module.IMAGE_SIZE), (236, 126, 154, 255)
    )
    soft_alpha = Image.new("L", soft_cutout.size, 128)
    for pixel_index in range(3277):
        soft_alpha.putpixel(
            (pixel_index % module.IMAGE_SIZE, pixel_index // module.IMAGE_SIZE), 16
        )
    soft_cutout.putalpha(soft_alpha)

    normalized, summary = module.validate_and_normalize_model_alpha(soft_cutout)
    repeated, repeated_summary = module.validate_and_normalize_model_alpha(soft_cutout)

    assert normalized.tobytes() == repeated.tobytes()
    assert summary == repeated_summary == {
        "minimum": 0,
        "maximum": 255,
        "transparentPixels": 3277,
        "opaquePixels": 62259,
    }
    assert module.alpha_summary(normalized) == summary
    assert normalized.getchannel("A").getextrema() == (0, 255)


@pytest.mark.parametrize(
    ("starting_alpha", "replacement_count", "replacement_alpha", "expected_error"),
    [
        (255, 0, 0, "low-alpha background"),
        (0, 0, 0, "high-alpha foreground"),
        (255, 3276, 0, "low-alpha background"),
        (0, 3276, 128, "high-alpha foreground"),
        (55, 0, 0, "low-alpha background"),
    ],
    ids=(
        "fully-opaque",
        "fully-transparent",
        "insufficient-background",
        "insufficient-foreground",
        "low-confidence",
    ),
)
def test_raw_model_alpha_rejects_unusable_masks(
    starting_alpha: int,
    replacement_count: int,
    replacement_alpha: int,
    expected_error: str,
) -> None:
    from PIL import Image

    module = load_media_smoke_module()
    cutout = Image.new("RGBA", (module.IMAGE_SIZE, module.IMAGE_SIZE), (236, 126, 154, 255))
    alpha = Image.new("L", cutout.size, starting_alpha)
    for pixel_index in range(replacement_count):
        alpha.putpixel(
            (pixel_index % module.IMAGE_SIZE, pixel_index // module.IMAGE_SIZE),
            replacement_alpha,
        )
    cutout.putalpha(alpha)

    with pytest.raises(module.VerificationError, match=expected_error):
        module.validate_and_normalize_model_alpha(cutout)


def test_raw_model_alpha_requires_an_alpha_channel() -> None:
    from PIL import Image

    module = load_media_smoke_module()

    with pytest.raises(module.VerificationError, match="alpha channel"):
        module.validate_and_normalize_model_alpha(
            Image.new("RGB", (module.IMAGE_SIZE, module.IMAGE_SIZE), (236, 126, 154))
        )


def test_media_helper_rejects_result_path_outside_work_dir(tmp_path: Path) -> None:
    paths = prepare_media_smoke_paths(tmp_path)
    outside_result = tmp_path / "outside-result.json"
    completed = subprocess.run(
        [
            sys.executable,
            str(MEDIA_VERIFY),
            *media_smoke_arguments(
                models_root=paths["models_root"],
                ffmpeg=paths["ffmpeg"],
                ffprobe=paths["ffprobe"],
                magick=paths["magick"],
                cwebp=paths["cwebp"],
                work_dir=paths["work_dir"],
                result_json=outside_result,
            ),
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode != 0
    assert "result" in completed.stderr.casefold()
    assert not outside_result.exists()
    assert not paths["work_dir"].exists()


def test_media_helper_requires_a_new_private_work_directory(tmp_path: Path) -> None:
    paths = prepare_media_smoke_paths(tmp_path)
    paths["work_dir"].mkdir()

    completed = subprocess.run(
        [
            sys.executable,
            str(MEDIA_VERIFY),
            *media_smoke_arguments(
                models_root=paths["models_root"],
                ffmpeg=paths["ffmpeg"],
                ffprobe=paths["ffprobe"],
                magick=paths["magick"],
                cwebp=paths["cwebp"],
                work_dir=paths["work_dir"],
                result_json=paths["result_json"],
            ),
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode != 0
    assert "must not already exist" in completed.stderr.casefold()
    assert not list(paths["work_dir"].iterdir())


def test_media_helper_rejects_a_junction_ancestor_before_creating_the_child(tmp_path: Path) -> None:
    paths = prepare_media_smoke_paths(tmp_path)
    target_parent = tmp_path / "junction-target"
    target_parent.mkdir()
    junction_parent = tmp_path / "junction-parent"
    work_dir = junction_parent / "must-not-be-created"
    result_json = work_dir / "result.json"
    create_windows_junction(junction_parent, target_parent)
    try:
        completed = subprocess.run(
            [
                sys.executable,
                str(MEDIA_VERIFY),
                *media_smoke_arguments(
                    models_root=paths["models_root"],
                    ffmpeg=paths["ffmpeg"],
                    ffprobe=paths["ffprobe"],
                    magick=paths["magick"],
                    cwebp=paths["cwebp"],
                    work_dir=work_dir,
                    result_json=result_json,
                ),
            ],
            cwd=REPO_ROOT,
            text=True,
            encoding="utf-8",
            errors="replace",
            capture_output=True,
            timeout=30,
            check=False,
        )

        assert completed.returncode != 0
        assert "reparse" in completed.stderr.casefold()
        assert not (target_parent / work_dir.name).exists()
        assert not (target_parent / work_dir.name / "result.json").exists()
    finally:
        if (target_parent / work_dir.name).exists():
            shutil.rmtree(target_parent / work_dir.name)
        if junction_parent.exists():
            os.rmdir(junction_parent)


def test_media_helper_rejects_a_preplaced_work_directory_symlink(tmp_path: Path) -> None:
    paths = prepare_media_smoke_paths(tmp_path)
    outside_directory = tmp_path / "outside"
    outside_directory.mkdir()
    try:
        paths["work_dir"].symlink_to(outside_directory, target_is_directory=True)
    except OSError as error:
        try:
            create_windows_junction(paths["work_dir"], outside_directory)
        except AssertionError as junction_error:
            raise AssertionError(
                f"Directory symlink and junction both unavailable: {error}; {junction_error}"
            ) from junction_error

    completed = subprocess.run(
        [
            sys.executable,
            str(MEDIA_VERIFY),
            *media_smoke_arguments(
                models_root=paths["models_root"],
                ffmpeg=paths["ffmpeg"],
                ffprobe=paths["ffprobe"],
                magick=paths["magick"],
                cwebp=paths["cwebp"],
                work_dir=paths["work_dir"],
                result_json=paths["result_json"],
            ),
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode != 0
    assert not list(outside_directory.iterdir())


def test_media_helper_runs_each_model_with_fake_tools_and_writes_json_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from PIL import Image

    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    rembg_calls = configure_fake_media_runtime(
        module, monkeypatch, command_log, soft_cutouts=True
    )
    monkeypatch.delenv("U2NET_HOME", raising=False)

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code == 0
    stdout_lines = capsys.readouterr().out.splitlines()
    assert len(stdout_lines) == 1
    assert rembg_calls == [
        ("new_session", "isnet-anime"),
        ("remove", "isnet-anime"),
        ("new_session", "u2net_human_seg"),
        ("remove", "u2net_human_seg"),
    ]
    assert os.environ["U2NET_HOME"] == str(paths["models_root"])
    payload = json.loads(paths["result_json"].read_text(encoding="utf-8"))
    assert set(payload) == {
        "schemaVersion",
        "tools",
        "source",
        "models",
        "webp",
        "preview",
        "interpolation",
    }
    assert payload["schemaVersion"] == 1
    assert set(payload["tools"]) == {"ffmpeg", "ffprobe", "magick", "cwebp"}
    assert payload["source"] == {
        "width": 256,
        "height": 256,
        "opencvBounds": [0, 0, 256, 256],
    }
    assert set(payload["models"]) == set(module.MODEL_NAMES)
    for model_name in module.MODEL_NAMES:
        assert set(payload["models"][model_name]) == {"relativePath", "alpha"}
        assert payload["models"][model_name]["alpha"] == {
            "minimum": 0,
            "maximum": 255,
            "transparentPixels": 38119,
            "opaquePixels": 27417,
        }
    assert payload["webp"] == {
        "relativePath": "cutout-isnet-anime.webp",
        "width": 256,
        "height": 256,
        "hasAlpha": True,
        "alphaMin": 0,
        "alphaMax": 255,
    }
    assert payload["preview"] == {"frames": 4, "durationSeconds": 0.4}
    assert payload["interpolation"] == {
        "relativePath": "rife-mid.png",
        "width": 64,
        "height": 64,
        "distinctFromInputs": True,
    }
    assert json.loads(stdout_lines[0])["webp"] == payload["webp"]
    for model_name in module.MODEL_NAMES:
        with Image.open(paths["work_dir"] / f"cutout-{model_name}.png") as persisted_cutout:
            assert module.alpha_summary(persisted_cutout.convert("RGBA")) == payload["models"][model_name]["alpha"]
    with Image.open(paths["work_dir"] / payload["webp"]["relativePath"]) as persisted_webp:
        assert module.alpha_summary(persisted_webp.convert("RGBA")) == payload["models"]["isnet-anime"]["alpha"]
    with Image.open(paths["work_dir"] / "preview.webp") as persisted_preview:
        assert persisted_preview.n_frames == 4
        for frame_number in range(persisted_preview.n_frames):
            persisted_preview.seek(frame_number)
            preview_alpha = module.alpha_summary(persisted_preview.copy().convert("RGBA"))
            assert preview_alpha["minimum"] == 0
            assert preview_alpha["maximum"] == 255
    assert any(command[0] == str(paths["magick"]) for command in command_log)
    assert any("-lossless" in command for command in command_log)
    assert any(command[0] == str(paths["ffprobe"]) for command in command_log)
    assert any(command[0] == str(paths["rife"]) for command in command_log)
    assert not list(paths["work_dir"].glob("*.tmp-*"))


def test_media_helper_accepts_locked_ffprobe_webp_timestamps_without_format_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    configure_fake_media_runtime(
        module,
        monkeypatch,
        command_log,
        include_ffprobe_format_duration=False,
    )

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code == 0
    payload = json.loads(paths["result_json"].read_text(encoding="utf-8"))
    assert payload["preview"] == {"frames": 4, "durationSeconds": 0.4}
    ffprobe_command = next(
        command for command in command_log if Path(command[0]).name.casefold() == "ffprobe.exe"
    )
    assert ffprobe_command == [
        str(paths["ffprobe"]),
        "-v",
        "error",
        "-count_frames",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=codec_type,width,height,nb_read_frames:frame=best_effort_timestamp_time",
        "-of",
        "json",
        str(paths["work_dir"] / "preview.webp"),
    ]


def test_media_helper_redirects_inherited_numba_cache_into_private_work_directory(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    outside_cache = tmp_path / "outside-numba-cache"
    command_log: list[list[str]] = []
    monkeypatch.setenv("NUMBA_CACHE_DIR", str(outside_cache))
    configure_fake_media_runtime(
        module,
        monkeypatch,
        command_log,
        expected_numba_cache=paths["work_dir"] / "numba-cache",
    )

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code == 0
    assert os.environ["NUMBA_CACHE_DIR"] == str(paths["work_dir"] / "numba-cache")
    assert not outside_cache.exists()


def test_media_helper_uses_an_explicit_contained_sibling_numba_cache(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    sibling_cache = tmp_path / "n"
    command_log: list[list[str]] = []
    configure_fake_media_runtime(
        module,
        monkeypatch,
        command_log,
        expected_numba_cache=sibling_cache,
    )

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
            numba_cache_dir=sibling_cache,
        )
    )

    assert exit_code == 0
    assert os.environ["NUMBA_CACHE_DIR"] == str(sibling_cache)


def test_media_helper_rejects_an_explicit_numba_cache_outside_the_owned_workspace(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    outside_cache = tmp_path.parent / "outside-numba-cache"

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
            numba_cache_dir=outside_cache,
        )
    )

    assert exit_code == 1
    assert "owned workspace sibling" in capsys.readouterr().err
    assert not outside_cache.exists()


def test_media_helper_rejects_a_preexisting_explicit_numba_cache(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    sibling_cache = tmp_path / "n"
    sibling_cache.mkdir()
    sentinel = sibling_cache / "foreign.txt"
    sentinel.write_text("preserve", encoding="utf-8")
    configure_fake_media_runtime(module, monkeypatch, [])

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
            numba_cache_dir=sibling_cache,
        )
    )

    assert exit_code == 1
    assert "must be new" in capsys.readouterr().err
    assert sentinel.read_text(encoding="utf-8") == "preserve"


def test_sibling_numba_cache_keeps_observed_locked_temporary_paths_below_max_path() -> None:
    short_tool_root = Path("C:/generic/desktop-companion/DCPR-00000000")
    default_tool_root = (
        Path("C:/Users/PetUser/AppData/Local")
        / "DesktopCompanionDev"
        / "pet-toolchain"
    )
    short_workspace = short_tool_root / "verify" / f"verify-{'0' * 32}"
    default_workspace = default_tool_root / "verify" / f"verify-{'0' * 32}"
    observed_longest_relative = Path(
        "foreground_7ae490adabd67a875187d1bac3e9724aa587038f"
    ) / "estimate_foreground_ml._resize_nearest_multichannel-5.py312.1.nbc"
    short_sibling_temporary = (
        str(short_workspace / "n" / observed_longest_relative)
        + f".tmp.{'0' * 16}"
    )
    default_sibling_temporary = (
        str(default_workspace / "n" / observed_longest_relative)
        + f".tmp.{'0' * 16}"
    )
    former_nested_temporary = (
        str(
            short_workspace
            / f"media-{'0' * 32}"
            / "numba-cache"
            / observed_longest_relative
        )
        + f".tmp.{'0' * 16}"
    )

    assert len(short_sibling_temporary) == 230
    assert len(former_nested_temporary) == 279
    assert len(short_sibling_temporary) < len(default_sibling_temporary) < 260
    assert 260 < len(former_nested_temporary)


@pytest.mark.parametrize(
    ("ffprobe_timestamps", "expected_duration"),
    [
        (("0.000000", "0.075000", "0.150000", "0.225000"), 0.325),
        (("0.000000", "0.110000", "0.220000", "0.330000"), 0.43),
        (("0.000000", "0.125000", "0.250000", "0.375000"), 0.475),
    ],
)
def test_media_helper_accepts_symmetric_ffprobe_timing_tolerance_boundaries(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    ffprobe_timestamps: tuple[str, ...],
    expected_duration: float,
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    configure_fake_media_runtime(
        module,
        monkeypatch,
        command_log,
        include_ffprobe_format_duration=False,
        ffprobe_timestamps=ffprobe_timestamps,
    )

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code == 0
    payload = json.loads(paths["result_json"].read_text(encoding="utf-8"))
    assert payload["preview"] == {
        "frames": 4,
        "durationSeconds": expected_duration,
    }


def test_media_helper_rejects_irregular_ffprobe_timestamps_even_with_legacy_duration(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    configure_fake_media_runtime(
        module,
        monkeypatch,
        command_log,
        ffprobe_timestamps=("0.000000", "0.050000", "0.200000", "0.300000"),
    )

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code != 0
    assert not paths["result_json"].exists()


def test_media_helper_rejects_duplicate_matching_ffprobe_streams(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    configure_fake_media_runtime(
        module,
        monkeypatch,
        command_log,
        duplicate_ffprobe_stream=True,
    )

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code != 0
    assert not paths["result_json"].exists()


def test_media_helper_rejects_a_one_frame_preview(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    configure_fake_media_runtime(module, monkeypatch, command_log, one_frame_preview=True)

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code != 0
    assert not paths["result_json"].exists()


def test_media_helper_rejects_cutouts_without_meaningful_transparency(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    configure_fake_media_runtime(module, monkeypatch, command_log, opaque_cutouts=True)

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code != 0
    assert not paths["result_json"].exists()


def test_media_helper_wraps_subprocess_timeouts_without_a_traceback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    module = load_media_smoke_module()

    class TimedOutProcess:
        pid = 12345
        returncode = 0

        def communicate(self, *, timeout: int) -> tuple[str, str]:
            raise subprocess.TimeoutExpired(
                ["fake-tool"], timeout, output="x" * 4096, stderr="y" * 4096
            )

    monkeypatch.setattr(module.subprocess, "Popen", lambda *args, **kwargs: TimedOutProcess())
    monkeypatch.setattr(module, "terminate_process_tree", lambda process: None)

    with pytest.raises(module.VerificationError, match="timed out") as failure:
        module.run_external(["fake-tool"])

    assert "Traceback" not in str(failure.value)
    assert len(str(failure.value)) < 1024


def test_media_helper_does_not_publish_result_after_a_fake_tool_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    module = load_media_smoke_module()
    paths = prepare_media_smoke_paths(tmp_path)
    command_log: list[list[str]] = []
    configure_fake_media_runtime(module, monkeypatch, command_log, fail_cwebp=True)

    exit_code = module.main(
        media_smoke_arguments(
            models_root=paths["models_root"],
            ffmpeg=paths["ffmpeg"],
            ffprobe=paths["ffprobe"],
            magick=paths["magick"],
            cwebp=paths["cwebp"],
            work_dir=paths["work_dir"],
            result_json=paths["result_json"],
        )
    )

    assert exit_code != 0
    assert not paths["result_json"].exists()
    assert any(command[0] == str(paths["cwebp"]) for command in command_log)

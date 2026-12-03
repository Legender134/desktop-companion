from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

import pytest

from .support import REPO_ROOT, VERIFY_SCRIPT, powershell_literal, run_common_script

QT_VERIFY = REPO_ROOT / "tools" / "verify_qt_webp.py"


def qt_python_for_toolchain_contract() -> Path | None:
    candidates = (
        Path(sys.executable).resolve(),
        Path(
            r"C:\path\to\PySide6\python.exe"
        ),
    )
    return next((candidate for candidate in candidates if candidate.is_file()), None)


def run_qt_webp_probe(
    interpreter: Path, image_path: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(interpreter), str(QT_VERIFY), str(image_path)],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_qt_probe_keeps_one_json_object_on_missing_webp(tmp_path: Path) -> None:
    interpreter = qt_python_for_toolchain_contract()
    if interpreter is None:
        pytest.skip("A PySide6-capable project interpreter is required")

    probe = run_qt_webp_probe(interpreter, tmp_path / "missing.webp")

    assert probe.returncode != 0
    assert len(probe.stdout.splitlines()) == 1
    assert json.loads(probe.stdout) == {
        "ok": False,
        "width": 0,
        "height": 0,
        "hasAlpha": False,
        "alphaMin": None,
        "alphaMax": None,
    }


def test_qt_probe_reports_real_transparent_webp_dimensions(tmp_path: Path) -> None:
    from PIL import Image

    interpreter = qt_python_for_toolchain_contract()
    if interpreter is None:
        pytest.skip("A PySide6-capable project interpreter is required")
    image_path = tmp_path / "transparent.webp"
    image = Image.new("RGBA", (7, 5), (16, 32, 64, 0))
    image.putpixel((3, 2), (240, 80, 20, 255))
    image.save(image_path, format="WEBP", lossless=True, exact=True)

    probe = run_qt_webp_probe(interpreter, image_path)

    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert len(probe.stdout.splitlines()) == 1
    assert json.loads(probe.stdout) == {
        "ok": True,
        "width": 7,
        "height": 5,
        "hasAlpha": True,
        "alphaMin": 0,
        "alphaMax": 255,
    }


def test_qt_verifier_clean_environment_supports_pyside6(tmp_path: Path) -> None:
    from PIL import Image

    interpreter = qt_python_for_toolchain_contract()
    if interpreter is None:
        pytest.skip("A PySide6-capable project interpreter is required")
    image_path = tmp_path / "clean-environment.webp"
    image = Image.new("RGBA", (7, 5), (16, 32, 64, 0))
    image.putpixel((3, 2), (240, 80, 20, 255))
    image.save(image_path, format="WEBP", lossless=True, exact=True)
    probe = run_common_script(
        f". {powershell_literal(VERIFY_SCRIPT)} "
        f"-QtPython {powershell_literal(interpreter)}; "
        "$result = Invoke-QtVerificationProcess "
        f"-PythonPath {powershell_literal(interpreter)} "
        f"-QtScript {powershell_literal(QT_VERIFY)} "
        f"-WebpPath {powershell_literal(image_path)}; "
        "$result.StdOut"
    )

    assert probe.returncode == 0, probe.stdout + probe.stderr
    assert json.loads(probe.stdout) == {
        "ok": True,
        "width": 7,
        "height": 5,
        "hasAlpha": True,
        "alphaMin": 0,
        "alphaMax": 255,
    }


def test_qt_probe_rejects_a_webp_without_fully_transparent_pixels(tmp_path: Path) -> None:
    interpreter = qt_python_for_toolchain_contract()
    if interpreter is None:
        pytest.skip("A PySide6-capable project interpreter is required")
    image_path = tmp_path / "opaque.webp"
    created = subprocess.run(
        [
            str(interpreter),
            "-c",
            (
                "from PySide6.QtGui import QImage; import sys; "
                "image = QImage(7, 5, QImage.Format.Format_RGBA8888); "
                "image.fill(0xFF402010); "
                "raise SystemExit(0 if image.save(sys.argv[1], 'WEBP') else 1)"
            ),
            str(image_path),
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert created.returncode == 0, created.stdout + created.stderr

    probe = run_qt_webp_probe(interpreter, image_path)

    assert probe.returncode != 0
    assert len(probe.stdout.splitlines()) == 1
    assert json.loads(probe.stdout) == {
        "ok": True,
        "width": 7,
        "height": 5,
        "hasAlpha": True,
        "alphaMin": 255,
        "alphaMax": 255,
    }

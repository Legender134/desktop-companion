from __future__ import annotations

import base64
import os
from pathlib import Path
import re
import shutil
import subprocess

REPO_ROOT = Path(__file__).resolve().parents[2]
LOCK_PATH = REPO_ROOT / "tools" / "pet-toolchain.lock.json"
MEDIA_LOCK = REPO_ROOT / "requirements" / "pet-media.txt"
COMMON_SCRIPT = REPO_ROOT / "scripts" / "pet_toolchain_common.ps1"
SETUP_SCRIPT = REPO_ROOT / "scripts" / "setup_pet_toolchain.ps1"
VERIFY_SCRIPT = REPO_ROOT / "scripts" / "verify_pet_toolchain.ps1"
WINDOWS_ABSOLUTE = re.compile(r"(?i)^[a-z]:[\\/]")


def iter_values(value: object):
    if isinstance(value, dict):
        for nested in value.values():
            yield from iter_values(nested)
    elif isinstance(value, list):
        for nested in value:
            yield from iter_values(nested)
    else:
        yield value


def powershell() -> str:
    executable = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    if executable is None:
        raise AssertionError("PowerShell is required")
    return executable


def powershell_literal(value: Path | str) -> str:
    return "'" + str(value).replace("'", "''") + "'"


def run_common_script(
    command: str, *, environment: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    script = (
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(COMMON_SCRIPT)}; "
        f"{command}"
    )
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    child_environment = os.environ.copy()
    if environment is not None:
        child_environment.update(environment)
    return subprocess.run(
        [
            powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded,
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
        env=child_environment,
    )


def run_setup_script(command: str) -> subprocess.CompletedProcess[str]:
    script = "$ErrorActionPreference = 'Stop'; " + command
    encoded = base64.b64encode(script.encode("utf-16-le")).decode("ascii")
    return subprocess.run(
        [
            powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-EncodedCommand",
            encoded,
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )


def create_windows_junction(link: Path, target: Path) -> None:
    created = subprocess.run(
        ["cmd.exe", "/d", "/c", "mklink", "/J", str(link), str(target)],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )
    assert created.returncode == 0, created.stdout + created.stderr
    assert link.exists() and link.is_dir()

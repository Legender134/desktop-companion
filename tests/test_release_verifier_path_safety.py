import os
from pathlib import Path
import shutil
import subprocess
from uuid import uuid4

import pytest


REPO_ROOT = Path(__file__).resolve().parents[1]
VERIFIER = REPO_ROOT / "scripts" / "verify_release.ps1"
WORK_ROOT = REPO_ROOT / "work"


@pytest.fixture(autouse=True)
def isolated_profile_data(tmp_path, monkeypatch):
    for name in ("APPDATA", "LOCALAPPDATA"):
        directory = tmp_path / name
        directory.mkdir()
        monkeypatch.setenv(name, str(directory))


def _powershell() -> str:
    bundled = REPO_ROOT / "work" / "tools" / "pwsh-7.5.5" / "pwsh.exe"
    if bundled.is_file():
        return str(bundled)
    executable = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    if executable is None:
        pytest.skip("PowerShell is required for release-verifier path tests")
    return executable


def _run_preflight(test_dir: Path, *, running_pet: bool = False) -> subprocess.CompletedProcess[str]:
    environment = os.environ.copy()
    environment["USERPROFILE"] = str(REPO_ROOT.parent)
    environment["PET_TEST_VERIFIER"] = str(VERIFIER)
    environment["PET_TEST_TARGET"] = str(test_dir)
    environment["PET_TEST_RUNNING"] = str(int(running_pet))
    # Exercise the preflight with a deterministic process inventory. Deployments
    # may already be running on a developer's machine or WMI may be restricted.
    probe = """
    function Get-CimInstance {
        [CmdletBinding()]
        param([string]$ClassName, [string]$Filter)
        if ($ClassName -ne 'Win32_Process' -or $Filter -ne "Name = 'DesktopCompanion.exe'") {
            throw "Unexpected process query: $ClassName $Filter"
        }
        if ($env:PET_TEST_RUNNING -eq '1') {
            [pscustomobject]@{ProcessId=12345; ExecutablePath='fixture'}
        }
    }
    & $env:PET_TEST_VERIFIER -Installer $env:PET_TEST_VERIFIER -TestDir $env:PET_TEST_TARGET -PreflightOnly
    """
    return subprocess.run(
        [
            _powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-Command",
            probe,
        ],
        cwd=REPO_ROOT,
        env=environment,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=60,
        check=False,
    )


@pytest.mark.skipif(os.name != "nt", reason="release verifier is Windows-only")
def test_documented_work_target_is_allowed_below_user_profile() -> None:
    test_dir = WORK_ROOT / f"pytest-release-smoke-{uuid4().hex}"
    result = _run_preflight(test_dir)

    assert result.returncode == 0, result.stdout + result.stderr
    assert "PREFLIGHT PASSED" in result.stdout
    assert not test_dir.exists()


@pytest.mark.skipif(os.name != "nt", reason="release verifier is Windows-only")
def test_valid_work_target_still_rejects_a_running_pet() -> None:
    test_dir = WORK_ROOT / f"pytest-release-smoke-{uuid4().hex}"
    result = _run_preflight(test_dir, running_pet=True)
    assert result.returncode != 0
    assert "Refusing release verification" in result.stderr
    assert not test_dir.exists()


@pytest.mark.skipif(os.name != "nt", reason="release verifier is Windows-only")
@pytest.mark.parametrize("test_dir", [REPO_ROOT / "release-smoke", WORK_ROOT])
def test_preflight_rejects_targets_not_strictly_below_work(test_dir: Path) -> None:
    result = _run_preflight(test_dir)

    assert result.returncode != 0
    assert "must be a strict child of verifier-owned work root" in (
        result.stdout + result.stderr
    )

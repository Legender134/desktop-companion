from __future__ import annotations

import os
from pathlib import Path
import re
import shutil
import sys

import pytest

from .support import (
    LOCK_PATH,
    MEDIA_LOCK,
    SETUP_SCRIPT,
    powershell_literal,
    run_setup_script,
)

def copy_candidate_python(python_root: Path) -> Path:
    candidate = python_root / "Scripts" / "python.exe"
    candidate.parent.mkdir(parents=True)
    # Use the base executable's Windows version resources, which a venv
    # launcher may lack.
    shutil.copy2(Path(sys._base_executable), candidate)
    return candidate


def candidate_authenticode_result(candidate: Path) -> str:
    # Substitute the OS result for the test-owned executable. The publisher
    # policy and the installed launcher's actual signature still get checked.
    return (
        "function Get-AuthenticodeSignature { param($FilePath) "
        f"if ($FilePath -ieq {powershell_literal(candidate)}) {{ "
        "return [pscustomobject]@{ Status = 'Valid'; SignerCertificate = "
        "[pscustomobject]@{ Subject = $lock.pythonRuntime.authenticode.publishers[0] } } }; "
        "Microsoft.PowerShell.Security\\Get-AuthenticodeSignature -FilePath $FilePath }; "
    )


def test_setup_accepts_lone_cr_from_python_version_gates(tmp_path: Path) -> None:
    python_root = tmp_path / "python"
    candidate = copy_candidate_python(python_root)
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        f"{candidate_authenticode_result(candidate)}"
        "function Invoke-CheckedProcess { param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [hashtable]$Environment, [switch]$CleanEnvironment) "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = ''; StdErr = \"Python 3.12.10`r\" } }; "
        "Assert-TrustedBasePythonRuntime -LauncherPath 'C:\\trusted\\py.exe' -PythonRuntime $lock.pythonRuntime; "
        "$runtime = Assert-LockedPythonRuntime "
        f"-PythonRoot {powershell_literal(python_root)} -PythonRuntime $lock.pythonRuntime; "
        "if ($runtime.RuntimeVersion -cne 'Python 3.12.10') { throw 'candidate version was not trimmed' }; "
        "'lone-cr-python-version-accepted'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "lone-cr-python-version-accepted"


def test_setup_runs_candidate_python_isolated_in_a_clean_environment(tmp_path: Path) -> None:
    python_root = tmp_path / "python"
    candidate = copy_candidate_python(python_root)
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        f"{candidate_authenticode_result(candidate)}"
        "function Invoke-CheckedProcess { param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [hashtable]$Environment, [switch]$CleanEnvironment) "
        "if (-not $CleanEnvironment) { throw 'candidate Python did not use clean process environment' }; "
        "if (@($ArgumentList | Where-Object { $_ -ceq '-I' }).Count -ne 1 -or $ArgumentList[-1] -cne '--version') { "
        "throw 'candidate Python did not use isolated version probe' }; "
        "if ($Environment.PYTHONDONTWRITEBYTECODE -cne '1' -or $Environment.PYTHONNOUSERSITE -cne '1') { "
        "throw 'candidate Python environment was not hardened' }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = 'Python 3.12.10'; StdErr = '' } }; "
        "$runtime = Assert-LockedPythonRuntime "
        f"-PythonRoot {powershell_literal(python_root)} -PythonRuntime $lock.pythonRuntime; "
        "if ($runtime.RuntimeVersion -cne 'Python 3.12.10') { throw 'candidate Python result changed' }; "
        "'candidate-python-clean-and-isolated'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "candidate-python-clean-and-isolated"


def test_setup_uses_a_signed_absolute_python_launcher_despite_attacker_path(
    tmp_path: Path,
) -> None:
    attacker = tmp_path / "attacker-bin"
    attacker.mkdir()
    fake_launcher = attacker / "py.exe"
    fake_launcher.write_bytes(b"not-a-signed-python-launcher")
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        f"$env:PATH = {powershell_literal(str(attacker))} + ';' + $env:PATH; "
        "$pathCandidates = @(Get-Command -Name 'py.exe' -CommandType Application -All); "
        f"if (@($pathCandidates | Where-Object {{ $_.Source -ieq {powershell_literal(fake_launcher)} }}).Count -ne 1) {{ "
        "throw 'attacker launcher was not discoverable through PATH' }; "
        "$launcher = Resolve-TrustedPythonLauncher -PythonRuntime $lock.pythonRuntime; "
        "if (-not [System.IO.Path]::IsPathRooted($launcher)) { throw 'Python launcher was not made absolute' }; "
        f"if ($launcher -ieq {powershell_literal(fake_launcher)}) {{ throw 'attacker py.exe won PATH resolution' }}; "
        "$item = Get-Item -LiteralPath $launcher -Force; "
        "if (($item.Attributes -band [System.IO.FileAttributes]::ReparsePoint) -ne 0) { throw 'launcher reparse point was accepted' }; "
        "'trusted-absolute-python-launcher'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "trusted-absolute-python-launcher"


def test_setup_pip_harness_uses_clean_isolated_no_target_installation(
    tmp_path: Path,
) -> None:
    staging_root = tmp_path / "staging"
    python_root = staging_root / "python"
    candidate = copy_candidate_python(python_root)
    wheel_cache = tmp_path / "wheel-cache"
    wheel_cache.mkdir()
    outside = tmp_path / "outside-target"
    attacker_config = tmp_path / "attacker-pip.ini"
    attacker_config.write_text("[global]\ntarget = ignored\n", encoding="utf-8")
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        f"{candidate_authenticode_result(candidate)}"
        f"$env:PIP_TARGET = {powershell_literal(outside)}; "
        f"$env:PIP_CONFIG_FILE = {powershell_literal(attacker_config)}; "
        "$script:seen = @(); "
        "function Invoke-CheckedProcess { param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [hashtable]$Environment, [switch]$CleanEnvironment) "
        "if (-not $CleanEnvironment) { throw 'Python stage inherited its parent environment' }; "
        "$script:seen += [pscustomobject]@{ FilePath = $FilePath; Arguments = @($ArgumentList); Environment = $Environment }; "
        "if ($ArgumentList -contains 'install') { "
        "foreach ($required in @('-I', '-m', 'pip', '--isolated', '--require-hashes', '--only-binary=:all:', '--no-cache-dir', '--no-compile', '--disable-pip-version-check', '--no-input')) { "
        "if ($ArgumentList -notcontains $required) { throw ('missing isolated pip argument: ' + $required) } }; "
        "if ($ArgumentList -notcontains '--no-index' -or $ArgumentList -notcontains '--find-links') { throw 'nonempty wheel cache did not use the offline pip branch' }; "
        "if ($Environment.ContainsKey('PIP_TARGET') -or $Environment.PIP_CONFIG_FILE -cne 'NUL') { throw 'attacker pip environment survived' }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = ''; StdErr = '' } }; "
        "if ($ArgumentList -contains 'freeze') { "
        "if ($ArgumentList -notcontains '-I' -or $ArgumentList -notcontains '--isolated') { throw 'freeze was not isolated' }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = 'example==1'; StdErr = '' } }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = 'Python 3.12.10'; StdErr = '' } }; "
        "$installed = Install-LockedPython "
        f"-StagingRoot {powershell_literal(staging_root)} -RequirementsPath {powershell_literal(MEDIA_LOCK)} "
        f"-WheelCache {powershell_literal(wheel_cache)} -PythonRuntime $lock.pythonRuntime; "
        "if ($installed.Freeze.Count -ne 1 -or $installed.Freeze[0] -cne 'example==1') { throw 'pip freeze result changed' }; "
        "if (@($script:seen | Where-Object { -not [System.IO.Path]::IsPathRooted($_.FilePath) }).Count -ne 0) { throw 'Python executable was not absolute' }; "
        "'isolated-pip-harness-passed'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "isolated-pip-harness-passed"
    assert not outside.exists()


@pytest.mark.parametrize(
    ("wheel_cache_argument", "case"),
    [("", "omitted"), ("-WheelCache ''", "empty")],
)
def test_setup_python_install_accepts_empty_wheel_cache_for_online_branch(
    tmp_path: Path, wheel_cache_argument: str, case: str
) -> None:
    staging_root = tmp_path / "staging"
    candidate = copy_candidate_python(staging_root / "python")
    install_call = (
        "Install-LockedPython "
        f"-StagingRoot {powershell_literal(staging_root)} "
        f"-RequirementsPath {powershell_literal(MEDIA_LOCK)} "
        f"{wheel_cache_argument} -PythonRuntime $lock.pythonRuntime"
    )
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        f"{candidate_authenticode_result(candidate)}"
        "$script:onlineInstallCount = 0; "
        "function Invoke-CheckedProcess { param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [hashtable]$Environment, [switch]$CleanEnvironment) "
        "if (-not $CleanEnvironment) { throw 'Python stage did not use clean environment' }; "
        "if ($ArgumentList -contains 'install') { "
        "$script:onlineInstallCount++; "
        "foreach ($required in @('-I', '-m', 'pip', '--isolated', '--require-hashes', '--only-binary=:all:', '--no-cache-dir', '--no-compile', '--disable-pip-version-check', '--no-input', '-r')) { "
        "if ($ArgumentList -notcontains $required) { throw ('missing online pip argument: ' + $required) } }; "
        "if ($ArgumentList -contains '--no-index' -or $ArgumentList -contains '--find-links') { throw 'empty wheel cache selected offline pip branch' }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = ''; StdErr = '' } }; "
        "if ($ArgumentList -contains 'freeze') { return [pscustomobject]@{ ExitCode = 0; StdOut = 'example==1'; StdErr = '' } }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = 'Python 3.12.10'; StdErr = '' } }; "
        "$installed = "
        + install_call
        + "; if ($script:onlineInstallCount -ne 1 -or $installed.Freeze[0] -cne 'example==1') { throw 'online Python installation did not complete through the intended branch' }; "
        f"'empty-wheel-cache-{case}-accepted'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == f"empty-wheel-cache-{case}-accepted"


def test_setup_wheel_cache_interfaces_share_an_empty_default() -> None:
    source = SETUP_SCRIPT.read_text(encoding="utf-8")
    function_start = source.index("function Install-LockedPython")
    function_end = source.index("\nfunction ", function_start + 1)
    internal_signature = source[function_start:function_end]

    assert re.search(r"\[string\]\$WheelCache\s*=\s*''", source)
    assert "[AllowEmptyString()][string]$WheelCache = ''" in internal_signature
    assert "[Parameter(Mandatory)][string]$WheelCache" not in internal_signature


@pytest.mark.parametrize("signature_case", ["unsigned", "replaced"])
def test_setup_rejects_untrusted_candidate_python_before_execution(
    tmp_path: Path, signature_case: str
) -> None:
    python_root = tmp_path / "python"
    candidate = python_root / "Scripts" / "python.exe"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(b"not-a-python-runtime")
    status = "NotSigned" if signature_case == "unsigned" else "Valid"
    subject = (
        ""
        if signature_case == "unsigned"
        else "CN=Unexpected Publisher, O=Unexpected Publisher, C=US"
    )
    command = (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$runtime = [pscustomobject]@{ executable = 'python.exe'; "
        "versionRegex = '^Python 3\\.12\\.\\d+$'; "
        "authenticode = [pscustomobject]@{ required = $true; publishers = @("
        "'CN=Python Software Foundation, O=Python Software Foundation, L=Beaverton, S=Oregon, C=US') } }; "
        f"$script:signatureStatus = '{status}'; $script:signatureSubject = '{subject}'; "
        "$script:processExecuted = $false; "
        "function Get-AuthenticodeSignature { param($FilePath) "
        "$certificate = if ([string]::IsNullOrWhiteSpace($script:signatureSubject)) { $null } "
        "else { [pscustomobject]@{ Subject = $script:signatureSubject } }; "
        "return [pscustomobject]@{ Status = $script:signatureStatus; SignerCertificate = $certificate } }; "
        "function Invoke-CheckedProcess { $script:processExecuted = $true; throw 'candidate process executed' }; "
        "$failure = $null; try { Assert-LockedPythonRuntime "
        f"-PythonRoot {powershell_literal(python_root)} -PythonRuntime $runtime | Out-Null }} catch {{ $failure = $_ }}; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'Authenticode|publisher') { "
        "throw 'untrusted Python runtime was not rejected at the signature boundary' }; "
        "if ($script:processExecuted) { throw 'untrusted candidate Python executed' }; "
        "'untrusted-python-stopped-before-execution'"
    )

    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "untrusted-python-stopped-before-execution"


def test_setup_accepts_the_signed_worktree_python_runtime_read_only() -> None:
    configured_interpreter = os.environ.get("PET_TOOLCHAIN_SIGNED_PYTHON")
    interpreter = Path(configured_interpreter or sys.executable).resolve()
    assert interpreter.is_file(), f"Configured Python executable is missing: {interpreter}"
    if configured_interpreter is None:
        signature = run_setup_script(
            f"(Get-AuthenticodeSignature -FilePath {powershell_literal(interpreter)}).Status.ToString()"
        )
        assert signature.returncode == 0, signature.stdout + signature.stderr
        if signature.stdout.strip() == "NotSigned":
            pytest.skip("a signed Python 3.12 virtual environment is required")
    assert interpreter.name.lower() == "python.exe" and interpreter.parent.name.lower() == "scripts"
    python_root = interpreter.parent.parent
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        "$runtime = Assert-LockedPythonRuntime "
        f"-PythonRoot {powershell_literal(python_root)} -PythonRuntime $lock.pythonRuntime; "
        "if ($runtime.RuntimePublisher -notmatch 'Python Software Foundation') { throw 'signed runtime publisher was not retained' }; "
        "if ($runtime.RuntimeVersion -notmatch '^Python 3\\.12\\.') { throw 'signed runtime version was not retained' }; "
        "'signed-python-runtime-accepted'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "signed-python-runtime-accepted"


def test_setup_removes_seeded_python_bytecode_with_only_contained_nonrecursive_deletes(
    tmp_path: Path,
) -> None:
    python_root = tmp_path / "python"
    bytecode = python_root / "Lib" / "site-packages" / "__pycache__" / "seed.pyc"
    empty_cache = python_root / "Lib" / "empty" / "__pycache__"
    retained_cache = python_root / "Lib" / "retained" / "__pycache__"
    bytecode.parent.mkdir(parents=True)
    empty_cache.mkdir(parents=True)
    retained_cache.mkdir(parents=True)
    bytecode.write_bytes(b"seed-bytecode")
    (retained_cache / "keep.txt").write_bytes(b"not-bytecode")
    command = (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$script:recursiveDeleteUsed = $false; "
        "function Remove-Item { $script:recursiveDeleteUsed = $true; throw 'recursive deletion is forbidden' }; "
        "Remove-PythonBytecodeArtifacts "
        f"-PythonRoot {powershell_literal(python_root)}; "
        f"if (Test-Path -LiteralPath {powershell_literal(bytecode)}) {{ throw 'seeded pyc remained' }}; "
        f"if (Test-Path -LiteralPath {powershell_literal(empty_cache)}) {{ throw 'empty cache remained' }}; "
        f"if (-not (Test-Path -LiteralPath {powershell_literal(retained_cache / 'keep.txt')})) {{ throw 'nonempty cache was removed' }}; "
        "if ($script:recursiveDeleteUsed) { throw 'cleanup used Remove-Item' }; "
        "'python-bytecode-cleanup-passed'"
    )

    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "python-bytecode-cleanup-passed"

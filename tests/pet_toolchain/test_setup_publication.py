from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys
import time

import pytest

from .support import (
    LOCK_PATH,
    MEDIA_LOCK,
    REPO_ROOT,
    SETUP_SCRIPT,
    powershell,
    powershell_literal,
    run_setup_script,
)

def version_ownership_harness(tool_root: Path, mode: str) -> str:
    return (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$root = {powershell_literal(tool_root)}; "
        f"$lockPath = {powershell_literal(LOCK_PATH)}; "
        f"$requirementsPath = {powershell_literal(MEDIA_LOCK)}; "
        "$script:fakeAsset = Join-Path (Split-Path -Parent $root) 'fake-asset.bin'; "
        "[System.IO.File]::WriteAllText($script:fakeAsset, 'asset'); "
        "$verifier = Join-Path (Split-Path -Parent $root) 'fake-verifier.ps1'; "
        "[System.IO.File]::WriteAllText($verifier, ''); "
        "$digest = Get-LockDigest -LockPath $lockPath -RequirementsPath $requirementsPath; "
        "$script:versionPath = Join-Path $root ('versions\\' + $digest); "
        f"$script:mode = '{mode}'; $script:verificationCount = 0; "
        "if ($script:mode -eq 'existing') { "
        "[System.IO.Directory]::CreateDirectory($script:versionPath) | Out-Null; "
        "[System.IO.File]::WriteAllText((Join-Path $script:versionPath 'sentinel.txt'), 'preserve') }; "
        "function Assert-FileDigest { param($Path, $ExpectedSize, $ExpectedSha256) }; "
        "function Open-VerifiedAsset { param($Asset, $DownloadsRoot) "
        "$stream = [System.IO.File]::Open($script:fakeAsset, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read); "
        "return [pscustomobject]@{ Path = $script:fakeAsset; Stream = $stream } }; "
        "function Assert-ExtractorVersion { param($ExtractorPath, $ExtractorLock) }; "
        "function Install-LockedTool { param($StagingRoot, $DownloadsRoot, $ToolKey, $ToolLock, $ExtractorPath) "
        "$root = Join-Path $StagingRoot ('tools\\' + $ToolKey); "
        "[System.IO.Directory]::CreateDirectory($root) | Out-Null; "
        "$relative = if ($ToolKey -eq 'imagemagick') { 'magick.exe' } elseif ($ToolKey -eq 'ffmpeg') { 'bin\\ffmpeg.exe' } elseif ($ToolKey -eq 'libwebp') { 'bin\\cwebp.exe' } else { 'rife-ncnn-vulkan.exe' }; "
        "$entry = Join-Path $root $relative; [System.IO.Directory]::CreateDirectory((Split-Path -Parent $entry)) | Out-Null; "
        "[System.IO.File]::WriteAllText($entry, $ToolKey); return $entry }; "
        "function Install-LockedPython { param($StagingRoot, $RequirementsPath, $WheelCache, $PythonRuntime) "
        "return [pscustomobject]@{ Interpreter = (Join-Path $StagingRoot 'python\\Scripts\\python.exe'); Freeze = @('example==1'); fileCount = 42; treeSha256 = ('a' * 64); RuntimeVersion = 'Python 3.12.10'; RuntimePublisher = 'CN=Python Software Foundation, O=Python Software Foundation, L=Beaverton, S=Oregon, C=US' } }; "
        "function Copy-LockedModels { param($StagingRoot, $DownloadsRoot, $Models) "
        "return [ordered]@{ 'isnet-anime' = 'models/isnet-anime.onnx'; 'u2net_human_seg' = 'models/u2net_human_seg.onnx' } }; "
        "function Invoke-ToolchainVerification { param($VerifierPath, $ToolRoot, $CandidateRoot, $QtPython) "
        "if ($script:mode -eq 'competing' -and $script:verificationCount -eq 0) { "
        "[System.IO.Directory]::CreateDirectory($script:versionPath) | Out-Null; "
        "[System.IO.File]::WriteAllText((Join-Path $script:versionPath 'sentinel.txt'), 'preserve') }; "
        "$script:verificationCount++ }; "
        "$failure = $null; try { Invoke-PetToolchainSetup -ToolRoot $root -LockPath $lockPath -RequirementsPath $requirementsPath -QtPython $script:fakeAsset -VerifierPath $verifier } catch { $failure = $_ }; "
        "if ($null -eq $failure) { throw 'expected version publication to fail' }; "
        "if ($failure.Exception.Message -notmatch 'version') { throw $failure }; "
        "if (-not (Test-Path -LiteralPath (Join-Path $script:versionPath 'sentinel.txt'))) { throw 'existing version was removed' }; "
        "'version-owner-preserved'"
    )


@pytest.mark.parametrize("mode", ["existing", "competing"])
def test_setup_preserves_a_version_not_owned_by_this_invocation(
    tmp_path: Path, mode: str
) -> None:
    result = run_setup_script(version_ownership_harness(tmp_path / "tool-root", mode))

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "version-owner-preserved"


def publication_harness(
    tool_root: Path,
    pointer_failure: bool,
    assert_verifier_tool_root: bool = False,
    *,
    staging_lock_mode: str = "",
) -> str:
    failure_override = (
        "function Write-CurrentPointerAtomically { param($Root, $LockDigest, $TemporaryPath) "
        "throw 'forced pointer failure' }; "
        if pointer_failure
        else ""
    )
    expected = "pointer-failure-contained" if pointer_failure else "published-forward-slashes"
    return (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$root = {powershell_literal(tool_root)}; "
        f"$lockPath = {powershell_literal(LOCK_PATH)}; "
        f"$requirementsPath = {powershell_literal(MEDIA_LOCK)}; "
        f"$script:assertVerifierToolRoot = ${str(assert_verifier_tool_root).lower()}; "
        "$script:verifiedToolRoots = @(); "
        f"$script:stagingLockMode = '{staging_lock_mode}'; "
        "$script:stagingLock = $null; $script:renameWaits = 0; "
        "if ($script:stagingLockMode) { function Start-Sleep { param([int]$Milliseconds) "
        "$script:renameWaits++; "
        "if ($script:stagingLockMode -eq 'transient') { $script:stagingLock.Dispose() } } }; "
        "$script:fakeAsset = Join-Path (Split-Path -Parent $root) 'publish-asset.bin'; "
        "[System.IO.File]::WriteAllText($script:fakeAsset, 'asset'); "
        "$verifier = Join-Path (Split-Path -Parent $root) 'publish-verifier.ps1'; "
        "[System.IO.File]::WriteAllText($verifier, ''); "
        "$digest = Get-LockDigest -LockPath $lockPath -RequirementsPath $requirementsPath; "
        "$versionPath = Join-Path $root ('versions\\' + $digest); "
        "function Open-VerifiedAsset { param($Asset, $DownloadsRoot) "
        "$stream = [System.IO.File]::Open($script:fakeAsset, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read); "
        "return [pscustomobject]@{ Path = $script:fakeAsset; Stream = $stream } }; "
        "function Assert-ExtractorVersion { param($ExtractorPath, $ExtractorLock) }; "
        "function Install-LockedTool { param($StagingRoot, $DownloadsRoot, $ToolKey, $ToolLock, $ExtractorPath) "
        "$toolRoot = Join-Path $StagingRoot ('tools\\' + $ToolKey); "
        "[System.IO.Directory]::CreateDirectory($toolRoot) | Out-Null; "
        "$relative = if ($ToolKey -eq 'imagemagick') { 'magick.exe' } elseif ($ToolKey -eq 'ffmpeg') { 'bin\\ffmpeg.exe' } else { 'bin\\cwebp.exe' }; "
        "$entry = Join-Path $toolRoot $relative; "
        "[System.IO.Directory]::CreateDirectory((Split-Path -Parent $entry)) | Out-Null; "
        "[System.IO.File]::WriteAllText($entry, $ToolKey); return $entry }; "
        "function Install-LockedPython { param($StagingRoot, $RequirementsPath, $WheelCache, $PythonRuntime) "
        "return [pscustomobject]@{ Interpreter = (Join-Path $StagingRoot 'python\\Scripts\\python.exe'); Freeze = @('example==1'); fileCount = 42; treeSha256 = ('a' * 64); RuntimeVersion = 'Python 3.12.10'; RuntimePublisher = 'CN=Python Software Foundation, O=Python Software Foundation, L=Beaverton, S=Oregon, C=US' } }; "
        "function Copy-LockedModels { param($StagingRoot, $DownloadsRoot, $Models) "
        "return [ordered]@{ 'isnet-anime' = 'models/isnet-anime.onnx'; 'u2net_human_seg' = 'models/u2net_human_seg.onnx' } }; "
        "function Invoke-ToolchainVerification { param($VerifierPath, $ToolRoot, $CandidateRoot, $QtPython) "
        "if ($script:assertVerifierToolRoot -and [string]::IsNullOrWhiteSpace($ToolRoot)) { "
        "throw 'verifier did not receive ToolRoot' }; "
        "if ($script:stagingLockMode -and $script:verifiedToolRoots.Count -eq 0) { "
        "$script:stagingLock = [System.IO.File]::Open((Join-Path $CandidateRoot 'installed.json'), "
        "[System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read) }; "
        "$script:verifiedToolRoots += $ToolRoot }; "
        f"{failure_override}"
        "$failure = $null; try { Invoke-PetToolchainSetup -ToolRoot $root -LockPath $lockPath -RequirementsPath $requirementsPath -QtPython $script:fakeAsset -VerifierPath $verifier } catch { $failure = $_ } "
        "finally { if ($null -ne $script:stagingLock) { $script:stagingLock.Dispose() } }; "
        + (
            "if ($null -eq $failure -or $failure.Exception.GetBaseException().HResult -notin @(0x80070005, 0x80070020)) { "
            "throw 'persistent staging lock did not report the Windows move error' }; "
            "if ($script:renameWaits -ne 5) { throw 'staging rename did not stop after five waits' }; "
            "if (Test-Path -LiteralPath (Join-Path $root 'current.json')) { throw 'pointer was published' }; "
            "if (Test-Path -LiteralPath $versionPath) { throw 'a locked version directory was published' }; "
            "'persistent-staging-lock-reported'"
            if staging_lock_mode == "persistent"
            else
            "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'pointer failure') { throw 'pointer failure was not reported' }; "
            "if (Test-Path -LiteralPath (Join-Path $root 'current.json')) { throw 'pointer was published after failure' }; "
            "if (Test-Path -LiteralPath $versionPath) { throw 'owned unpublished version was retained' }; "
            f"'{expected}'"
            if pointer_failure
            else "if ($null -ne $failure) { throw $failure }; "
            "if ($script:stagingLockMode -eq 'transient' -and $script:renameWaits -ne 1) { "
            "throw 'staging rename did not retry exactly once' }; "
            "$manifest = Get-Content -Raw -LiteralPath (Join-Path $versionPath 'installed.json') | ConvertFrom-Json -Depth 16; "
            "foreach ($toolKey in @('ffmpeg', 'imagemagick', 'libwebp', 'rife')) { "
            "$keys = @($manifest.assets.tools.$toolKey.PSObject.Properties.Name | Sort-Object); "
            "if (($keys -join ',') -cne 'sha256,size') { throw 'installed manifest tool schema changed' } }; "
            "$pythonKeys = @($manifest.python.PSObject.Properties.Name | Sort-Object); "
            "if (($pythonKeys -join ',') -cne 'fileCount,freeze,interpreter,runtimePublisher,runtimeVersion,treeSha256') { throw 'installed manifest Python schema was not migrated' }; "
            "if ($manifest.python.fileCount -ne 42 -or $manifest.python.treeSha256 -cne ('a' * 64)) { throw 'installed manifest Python inventory was not retained' }; "
            "if ($manifest.python.runtimeVersion -cne 'Python 3.12.10' -or $manifest.python.runtimePublisher -notmatch 'Python Software Foundation') { throw 'installed manifest Python runtime diagnostics were not retained' }; "
            "if ($manifest.entrypoints.tools.ffmpeg -ne 'tools/ffmpeg/bin/ffmpeg.exe') { throw 'installed path did not use forward slashes' }; "
            "if ($manifest.entrypoints.tools.ffmpeg.Contains('\\')) { throw 'installed path retains a backslash' }; "
            "if ($script:assertVerifierToolRoot) { "
            "if (@($script:verifiedToolRoots).Count -ne 2) { throw 'verifier was not called twice' }; "
            "$expectedRoot = [System.IO.Path]::GetFullPath($root); "
            "if (@($script:verifiedToolRoots | Where-Object { $_ -cne $expectedRoot }).Count -ne 0) { "
            "throw 'verifier received a non-canonical ToolRoot' } }; "
            "if (-not (Test-Path -LiteralPath (Join-Path $root 'current.json'))) { throw 'pointer was not published' }; "
            f"'{expected}'"
        )
    )


def test_successful_publication_writes_forward_slash_entrypoints(tmp_path: Path) -> None:
    result = run_setup_script(publication_harness(tmp_path / "tool-root", False))

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("published-forward-slashes")


def test_setup_forwards_canonical_tool_root_to_both_verifier_invocations(
    tmp_path: Path,
) -> None:
    result = run_setup_script(
        publication_harness(
            tmp_path / "tool-root", False, assert_verifier_tool_root=True
        )
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("published-forward-slashes")


@pytest.mark.parametrize(
    ("mode", "expected"),
    [("transient", "published-forward-slashes"), ("persistent", "persistent-staging-lock-reported")],
)
def test_staging_rename_has_a_bounded_retry_for_open_windows_handles(
    tmp_path: Path, mode: str, expected: str
) -> None:
    # Open installed.json without Delete sharing and release it at the first retry.
    result = run_setup_script(
        publication_harness(tmp_path / "tool-root", False, staging_lock_mode=mode)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith(expected)


def test_pointer_failure_never_publishes_and_removes_only_owned_version(tmp_path: Path) -> None:
    result = run_setup_script(publication_harness(tmp_path / "tool-root", True))

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "pointer-failure-contained"


def concurrent_publication_script(
    *,
    tool_root: Path,
    lock_path: Path,
    label: str,
    ready_path: Path,
    release_path: Path,
    hold_pointer_write: bool,
) -> str:
    return (
        "$ErrorActionPreference = 'Stop'; "
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$root = {powershell_literal(tool_root)}; "
        f"$lockPath = {powershell_literal(lock_path)}; "
        f"$requirementsPath = {powershell_literal(MEDIA_LOCK)}; "
        f"$script:readyPath = {powershell_literal(ready_path)}; "
        f"$script:releasePath = {powershell_literal(release_path)}; "
        f"$script:holdPointerWrite = ${str(hold_pointer_write).lower()}; "
        f"$script:fakeAsset = Join-Path (Split-Path -Parent $root) 'concurrent-{label}-asset.bin'; "
        "[System.IO.File]::WriteAllText($script:fakeAsset, 'asset'); "
        f"$verifier = Join-Path (Split-Path -Parent $root) 'concurrent-{label}-verifier.ps1'; "
        "[System.IO.File]::WriteAllText($verifier, ''); "
        "function Open-VerifiedAsset { param($Asset, $DownloadsRoot) "
        "$stream = [System.IO.File]::Open($script:fakeAsset, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read); "
        "return [pscustomobject]@{ Path = $script:fakeAsset; Stream = $stream } }; "
        "function Assert-ExtractorVersion { param($ExtractorPath, $ExtractorLock) }; "
        "function Install-LockedTool { param($StagingRoot, $DownloadsRoot, $ToolKey, $ToolLock, $ExtractorPath) "
        "$toolRoot = Join-Path $StagingRoot ('tools\\' + $ToolKey); "
        "[System.IO.Directory]::CreateDirectory($toolRoot) | Out-Null; "
        "$relative = if ($ToolKey -eq 'imagemagick') { 'magick.exe' } elseif ($ToolKey -eq 'ffmpeg') { 'bin\\ffmpeg.exe' } else { 'bin\\cwebp.exe' }; "
        "$entry = Join-Path $toolRoot $relative; "
        "[System.IO.Directory]::CreateDirectory((Split-Path -Parent $entry)) | Out-Null; "
        "[System.IO.File]::WriteAllText($entry, $ToolKey); return $entry }; "
        "function Install-LockedPython { param($StagingRoot, $RequirementsPath, $WheelCache, $PythonRuntime) "
        "return [pscustomobject]@{ Interpreter = (Join-Path $StagingRoot 'python\\Scripts\\python.exe'); Freeze = @('example==1'); fileCount = 42; treeSha256 = ('a' * 64); RuntimeVersion = 'Python 3.12.10'; RuntimePublisher = 'CN=Python Software Foundation, O=Python Software Foundation, L=Beaverton, S=Oregon, C=US' } }; "
        "function Copy-LockedModels { param($StagingRoot, $DownloadsRoot, $Models) "
        "return [ordered]@{ 'isnet-anime' = 'models/isnet-anime.onnx'; 'u2net_human_seg' = 'models/u2net_human_seg.onnx' } }; "
        "function Invoke-ToolchainVerification { param($VerifierPath, $ToolRoot, $CandidateRoot, $QtPython) }; "
        "function Write-Utf8FileAndFlush { param($Root, $Path, $Text, $Stream) "
        "$bytes = [System.Text.UTF8Encoding]::new($false).GetBytes($Text); "
        "$ownedStream = $null -eq $Stream; if ($ownedStream) { $Stream = [System.IO.File]::Open($Path, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None) }; "
        "try { $Stream.Write($bytes, 0, $bytes.Length); $Stream.Flush($true) } finally { if ($ownedStream) { $Stream.Dispose() } }; "
        "if ($script:holdPointerWrite -and [System.IO.Path]::GetFileName($Path).StartsWith('current.json.tmp')) { "
        "[System.IO.File]::WriteAllText($script:readyPath, 'ready'); "
        "$deadline = [System.DateTime]::UtcNow.AddSeconds(10); "
        "while (-not (Test-Path -LiteralPath $script:releasePath) -and [System.DateTime]::UtcNow -lt $deadline) { Start-Sleep -Milliseconds 25 }; "
        "if (-not (Test-Path -LiteralPath $script:releasePath)) { throw 'concurrent publication release did not arrive' } } }; "
        "Invoke-PetToolchainSetup -ToolRoot $root -LockPath $lockPath -RequirementsPath $requirementsPath "
        "-QtPython $script:fakeAsset -VerifierPath $verifier; "
        f"'concurrent-{label}-published'"
    )


def test_two_different_digests_publish_without_cross_deleting_pointer_state(
    tmp_path: Path,
) -> None:
    tool_root = tmp_path / "tool-root"
    lock_a = tmp_path / "lock-a.json"
    lock_b = tmp_path / "lock-b.json"
    lock_a.write_bytes(LOCK_PATH.read_bytes())
    lock_b.write_bytes(b"\n" + LOCK_PATH.read_bytes())
    digest_a = hashlib.sha256(lock_a.read_bytes() + MEDIA_LOCK.read_bytes()).hexdigest()
    digest_b = hashlib.sha256(lock_b.read_bytes() + MEDIA_LOCK.read_bytes()).hexdigest()
    ready_path = tmp_path / "first-pointer-temp-created"
    release_path = tmp_path / "release-first-pointer-publish"
    first_script = tmp_path / "first-publish.ps1"
    second_script = tmp_path / "second-publish.ps1"
    first_script.write_text(
        concurrent_publication_script(
            tool_root=tool_root,
            lock_path=lock_a,
            label="first",
            ready_path=ready_path,
            release_path=release_path,
            hold_pointer_write=True,
        ),
        encoding="utf-8",
    )
    second_script.write_text(
        concurrent_publication_script(
            tool_root=tool_root,
            lock_path=lock_b,
            label="second",
            ready_path=ready_path,
            release_path=release_path,
            hold_pointer_write=False,
        ),
        encoding="utf-8",
    )
    first_process = subprocess.Popen(
        [powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(first_script)],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    second_process: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 10
        while not ready_path.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert ready_path.exists(), "first publication did not hold its temporary pointer"

        second_process = subprocess.Popen(
            [powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(second_script)],
            cwd=REPO_ROOT,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
        )
        time.sleep(1)
        release_path.write_text("release", encoding="utf-8")
        first_stdout, first_stderr = first_process.communicate(timeout=20)
        second_stdout, second_stderr = second_process.communicate(timeout=20)
    finally:
        if first_process.poll() is None:
            first_process.kill()
            first_process.wait(timeout=5)
        if second_process is not None and second_process.poll() is None:
            second_process.kill()
            second_process.wait(timeout=5)

    assert first_process.returncode == 0, first_stdout + first_stderr
    assert second_process is not None
    assert second_process.returncode == 0, second_stdout + second_stderr
    current = json.loads((tool_root / "current.json").read_text(encoding="utf-8"))
    assert current["lockDigest"] in {digest_a, digest_b}
    assert current["version"] == f"versions/{current['lockDigest']}"
    assert (tool_root / current["version"] / "installed.json").is_file()
    for digest in (digest_a, digest_b):
        manifest_path = tool_root / "versions" / digest / "installed.json"
        assert json.loads(manifest_path.read_text(encoding="utf-8"))["lockDigest"] == digest
    assert not list(tool_root.glob("current.json.tmp"))
    assert not list(tool_root.glob("current.json.tmp.*"))


def foreign_pointer_tmp_failure_harness(tool_root: Path, lock_path: Path) -> str:
    return (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$root = {powershell_literal(tool_root)}; "
        f"$lockPath = {powershell_literal(lock_path)}; "
        f"$requirementsPath = {powershell_literal(MEDIA_LOCK)}; "
        "$script:fakeAsset = Join-Path (Split-Path -Parent $root) 'foreign-temp-asset.bin'; "
        "[System.IO.File]::WriteAllText($script:fakeAsset, 'asset'); "
        "$verifier = Join-Path (Split-Path -Parent $root) 'foreign-temp-verifier.ps1'; "
        "[System.IO.File]::WriteAllText($verifier, ''); "
        "$digest = Get-LockDigest -LockPath $lockPath -RequirementsPath $requirementsPath; "
        "$versionPath = Join-Path $root ('versions\\' + $digest); "
        "$oldVersion = Join-Path $root 'versions\\old-complete-version'; "
        "[System.IO.Directory]::CreateDirectory($oldVersion) | Out-Null; "
        "[System.IO.File]::WriteAllText((Join-Path $oldVersion 'installed.json'), '{\"lockDigest\":\"old-complete-version\"}'); "
        "$oldPointer = '{\"lockDigest\":\"old-complete-version\",\"version\":\"versions/old-complete-version\"}'; "
        "[System.IO.File]::WriteAllText((Join-Path $root 'current.json'), $oldPointer); "
        "[System.IO.File]::WriteAllText((Join-Path $root 'current.json.tmp'), 'foreign-temp'); "
        "function Open-VerifiedAsset { param($Asset, $DownloadsRoot) "
        "$stream = [System.IO.File]::Open($script:fakeAsset, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::Read); "
        "return [pscustomobject]@{ Path = $script:fakeAsset; Stream = $stream } }; "
        "function Assert-ExtractorVersion { param($ExtractorPath, $ExtractorLock) }; "
        "function Install-LockedTool { param($StagingRoot, $DownloadsRoot, $ToolKey, $ToolLock, $ExtractorPath) "
        "$toolRoot = Join-Path $StagingRoot ('tools\\' + $ToolKey); "
        "[System.IO.Directory]::CreateDirectory($toolRoot) | Out-Null; "
        "$relative = if ($ToolKey -eq 'imagemagick') { 'magick.exe' } elseif ($ToolKey -eq 'ffmpeg') { 'bin\\ffmpeg.exe' } else { 'bin\\cwebp.exe' }; "
        "$entry = Join-Path $toolRoot $relative; "
        "[System.IO.Directory]::CreateDirectory((Split-Path -Parent $entry)) | Out-Null; "
        "[System.IO.File]::WriteAllText($entry, $ToolKey); return $entry }; "
        "function Install-LockedPython { param($StagingRoot, $RequirementsPath, $WheelCache, $PythonRuntime) "
        "return [pscustomobject]@{ Interpreter = (Join-Path $StagingRoot 'python\\Scripts\\python.exe'); Freeze = @('example==1'); fileCount = 42; treeSha256 = ('a' * 64); RuntimeVersion = 'Python 3.12.10'; RuntimePublisher = 'CN=Python Software Foundation, O=Python Software Foundation, L=Beaverton, S=Oregon, C=US' } }; "
        "function Copy-LockedModels { param($StagingRoot, $DownloadsRoot, $Models) "
        "return [ordered]@{ 'isnet-anime' = 'models/isnet-anime.onnx'; 'u2net_human_seg' = 'models/u2net_human_seg.onnx' } }; "
        "function Invoke-ToolchainVerification { param($VerifierPath, $ToolRoot, $CandidateRoot, $QtPython) }; "
        "function Write-Utf8FileAndFlush { param($Root, $Path, $Text, $Stream) "
        "$bytes = [System.Text.UTF8Encoding]::new($false).GetBytes($Text); "
        "$ownedStream = $null -eq $Stream; if ($ownedStream) { $Stream = [System.IO.File]::Open($Path, [System.IO.FileMode]::CreateNew, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None) }; "
        "try { $Stream.Write($bytes, 0, $bytes.Length); $Stream.Flush($true) } finally { if ($ownedStream) { $Stream.Dispose() } }; "
        "if ([System.IO.Path]::GetFileName($Path).StartsWith('current.json.tmp')) { throw 'forced pointer write failure' } }; "
        "$failure = $null; try { Invoke-PetToolchainSetup -ToolRoot $root -LockPath $lockPath -RequirementsPath $requirementsPath -QtPython $script:fakeAsset -VerifierPath $verifier } catch { $failure = $_ }; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'forced pointer write failure') { throw 'pointer failure was not reported' }; "
        "if ((Get-Content -Raw -LiteralPath (Join-Path $root 'current.json')) -cne $oldPointer) { throw 'existing pointer changed' }; "
        "if (-not (Test-Path -LiteralPath (Join-Path $oldVersion 'installed.json'))) { throw 'existing version was removed' }; "
        "if ((Get-Content -Raw -LiteralPath (Join-Path $root 'current.json.tmp')) -cne 'foreign-temp') { throw 'foreign pointer temporary file was changed' }; "
        "if (Test-Path -LiteralPath $versionPath) { throw 'failed invocation retained its owned version' }; "
        "if (@(Get-ChildItem -LiteralPath $root -Filter 'current.json.tmp*' -Force | Where-Object { $_.Name -ne 'current.json.tmp' }).Count -ne 0) { throw 'failed invocation retained a unique pointer temporary file' }; "
        "'foreign-temp-preserved'"
    )


def test_publish_failure_removes_only_its_unique_tmp_and_owned_version(
    tmp_path: Path,
) -> None:
    lock_path = tmp_path / "failure-lock.json"
    lock_path.write_bytes(b"\n" + LOCK_PATH.read_bytes())
    result = run_setup_script(
        foreign_pointer_tmp_failure_harness(tmp_path / "tool-root", lock_path)
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "foreign-temp-preserved"


def publish_mutex_holder_script(
    *, root: Path, ready_path: Path, release_path: Path, abandon: bool
) -> str:
    tail = "exit 0" if abandon else (
        "try { while (-not (Test-Path -LiteralPath $releasePath)) { Start-Sleep -Milliseconds 25 } } "
        "finally { $mutex.ReleaseMutex(); $mutex.Dispose() }"
    )
    return (
        "$ErrorActionPreference = 'Stop'; "
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$root = {powershell_literal(root)}; "
        f"$readyPath = {powershell_literal(ready_path)}; "
        f"$releasePath = {powershell_literal(release_path)}; "
        "$mutex = Enter-PetToolchainPublishMutex -Root $root -TimeoutSeconds 5; "
        "[System.IO.File]::WriteAllText($readyPath, 'ready'); "
        f"{tail}"
    )


def test_publish_mutex_hides_tool_root_and_times_out_for_another_process(
    tmp_path: Path,
) -> None:
    root = tmp_path / "tool-root"
    ready_path = tmp_path / "mutex-ready"
    release_path = tmp_path / "mutex-release"
    holder = tmp_path / "hold-publish-mutex.ps1"
    holder.write_text(
        publish_mutex_holder_script(
            root=root,
            ready_path=ready_path,
            release_path=release_path,
            abandon=False,
        ),
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(holder)],
        cwd=REPO_ROOT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 10
        while not ready_path.exists() and time.monotonic() < deadline:
            time.sleep(0.025)
        assert ready_path.exists(), "mutex holder did not start"
        result = run_setup_script(
            ". "
            f"{powershell_literal(SETUP_SCRIPT)} "
            f"-QtPython {powershell_literal(Path(sys.executable))}; "
            f"$root = {powershell_literal(root)}; "
            "$name = Get-PetToolchainPublishMutexName -Root $root; "
            "if ($name.Contains($root)) { throw 'mutex name leaked the tool root' }; "
            "$failure = $null; try { $mutex = Enter-PetToolchainPublishMutex -Root $root -TimeoutSeconds 1; "
            "try { throw 'mutex unexpectedly acquired' } finally { $mutex.ReleaseMutex(); $mutex.Dispose() } } "
            "catch { $failure = $_ }; "
            "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'Timed out waiting') { throw $failure }; "
            "'publish-mutex-timeout-observed'"
        )
    finally:
        release_path.write_text("release", encoding="utf-8")
        if process.poll() is None:
            assert process.wait(timeout=10) == 0

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "publish-mutex-timeout-observed"


def test_publish_mutex_recovers_an_abandoned_owner(tmp_path: Path) -> None:
    root = tmp_path / "tool-root"
    ready_path = tmp_path / "abandoned-mutex-ready"
    holder = tmp_path / "abandon-publish-mutex.ps1"
    holder.write_text(
        publish_mutex_holder_script(
            root=root,
            ready_path=ready_path,
            release_path=tmp_path / "unused-release",
            abandon=True,
        ),
        encoding="utf-8",
    )
    process = subprocess.Popen(
        [powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(holder)],
        cwd=REPO_ROOT,
        text=True,
    )
    assert process.wait(timeout=10) == 0
    assert ready_path.exists(), "abandoned mutex holder did not acquire the mutex"

    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$mutex = Enter-PetToolchainPublishMutex "
        f"-Root {powershell_literal(root)} -TimeoutSeconds 2; "
        "try { 'abandoned-publish-mutex-recovered' } finally { $mutex.ReleaseMutex(); $mutex.Dispose() }"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert "abandoned-publish-mutex-recovered" in result.stdout
    assert "abandoned" in (result.stdout + result.stderr).casefold()


def test_actual_pointer_publication_preserves_an_unrelated_fixed_tmp(
    tmp_path: Path,
) -> None:
    root = tmp_path / "tool-root"
    digest = "a" * 64
    temporary = root / f"current.json.tmp.{'b' * 32}"
    command = (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$root = {powershell_literal(root)}; "
        f"$digest = '{digest}'; "
        "$version = Join-Path $root ('versions\\' + $digest); "
        "[System.IO.Directory]::CreateDirectory($version) | Out-Null; "
        "[System.IO.File]::WriteAllText((Join-Path $version 'installed.json'), ('{\"lockDigest\":\"' + $digest + '\"}')); "
        "[System.IO.File]::WriteAllText((Join-Path $root 'current.json.tmp'), 'foreign-temp'); "
        "Write-CurrentPointerAtomically -Root $root -LockDigest $digest "
        f"-TemporaryPath {powershell_literal(temporary)}; "
        "$pointer = Get-Content -Raw -LiteralPath (Join-Path $root 'current.json') | ConvertFrom-Json; "
        "if ($pointer.lockDigest -cne $digest -or $pointer.version -cne ('versions/' + $digest)) { throw 'pointer mismatch' }; "
        "if ((Get-Content -Raw -LiteralPath (Join-Path $root 'current.json.tmp')) -cne 'foreign-temp') { throw 'foreign fixed tmp changed' }; "
        f"if (Test-Path -LiteralPath {powershell_literal(temporary)}) {{ throw 'owned unique tmp remained' }}; "
        "'actual-pointer-published'"
    )

    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "actual-pointer-published"

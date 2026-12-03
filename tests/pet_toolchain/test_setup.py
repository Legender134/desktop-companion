from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import stat
import sys
from urllib.parse import urlparse
from pathlib import Path, PurePosixPath

import pytest

from .support import (
    LOCK_PATH,
    MEDIA_LOCK,
    REPO_ROOT,
    SETUP_SCRIPT,
    powershell_literal,
    run_common_script,
    run_setup_script,
)

TINY_EXTRACTOR_PAYLOAD = b"tiny-locked-extractor\n"


def test_setup_accepts_locked_extractor_version_with_crlf_output() -> None:
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        "function Invoke-CheckedProcess { param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds) "
        "return [pscustomobject]@{ ExitCode = 0; "
        "StdOut = \"`r`n7-Zip (r) 26.02 (x86) : Igor Pavlov : Public domain : 2026-06-25`r`n\"; StdErr = '' } }; "
        "Assert-ExtractorVersion -ExtractorPath 'C:\\locked\\7zr.exe' -ExtractorLock $lock.extractor; "
        "'crlf-extractor-version-accepted'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "crlf-extractor-version-accepted"


def test_setup_accepts_immutable_real_cached_locked_extractor() -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    extractor = manifest["extractor"]
    local_app_data = os.environ.get("LOCALAPPDATA")
    if not local_app_data:
        pytest.skip("portable environment lacks LOCALAPPDATA for cached extractor fixture")

    url_basename = PurePosixPath(urlparse(extractor["url"]).path).name
    assert url_basename
    default_tool_root = Path(local_app_data) / "DesktopCompanionDev" / "pet-toolchain"
    cache_path = (
        default_tool_root
        / "downloads"
        / f"{extractor['sha256']}-{url_basename}"
    )
    if not cache_path.exists():
        pytest.skip("portable environment lacks the exact locked cached extractor fixture")

    reparse_point = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x400)
    def assert_cache_path_is_regular_and_reparse_free() -> None:
        current = cache_path
        while True:
            entry = current.lstat()
            assert not (getattr(entry, "st_file_attributes", 0) & reparse_point), (
                f"cached extractor path contains reparse point: {current}"
            )
            if current == cache_path:
                assert stat.S_ISREG(entry.st_mode), "cached extractor is not a regular file"
            else:
                assert stat.S_ISDIR(entry.st_mode), (
                    f"cached extractor ancestor is not a directory: {current}"
                )
            if current.parent == current:
                break
            current = current.parent

    assert_cache_path_is_regular_and_reparse_free()

    before = cache_path.stat()
    before_hash = hashlib.sha256(cache_path.read_bytes()).hexdigest()
    assert before.st_size == extractor["size"]
    assert before_hash == extractor["sha256"]

    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        f"Assert-ExtractorVersion -ExtractorPath {powershell_literal(cache_path)} "
        "-ExtractorLock $lock.extractor; "
        "'real-cached-extractor-accepted'"
    )

    assert_cache_path_is_regular_and_reparse_free()
    after = cache_path.stat()
    after_hash = hashlib.sha256(cache_path.read_bytes()).hexdigest()
    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "real-cached-extractor-accepted"
    assert after.st_size == before.st_size == extractor["size"]
    assert after_hash == before_hash == extractor["sha256"]
    assert after.st_mtime_ns == before.st_mtime_ns


@pytest.mark.parametrize("tamper", ["missing", "extra", "changed", "dll_replaced"])
def test_setup_rejects_tampered_flattened_tool_inventory_before_process_execution(
    tmp_path: Path, tamper: str
) -> None:
    tool_root = tmp_path / "tool"
    bin_root = tool_root / "bin"
    bin_root.mkdir(parents=True)
    expected_executable = b"tool"
    expected_dll = b"dll!"
    (bin_root / "tool.exe").write_bytes(
        b"toOl" if tamper == "changed" else expected_executable
    )
    if tamper != "missing":
        (bin_root / "library.dll").write_bytes(
            b"dLl!" if tamper == "dll_replaced" else expected_dll
        )
    if tamper == "extra":
        (tool_root / "unlocked.txt").write_bytes(b"extra")

    executable_sha = hashlib.sha256(expected_executable).hexdigest()
    dll_sha = hashlib.sha256(expected_dll).hexdigest()
    command = (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$script:processExecuted = $false; "
        "function Invoke-CheckedProcess { $script:processExecuted = $true; "
        "throw 'unexpected external process' }; "
        "$tool = [pscustomobject]@{ installedFiles = [pscustomobject]@{ "
        f"'bin/tool.exe' = [pscustomobject]@{{ size = 4; sha256 = '{executable_sha}' }}; "
        f"'bin/library.dll' = [pscustomobject]@{{ size = 4; sha256 = '{dll_sha}' }} "
        "} }; "
        "$failure = $null; try { Assert-InstalledToolInventory "
        f"-ToolRoot {powershell_literal(tool_root)} -ToolKey 'test-tool' -ToolLock $tool }} "
        "catch { $failure = $_ }; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'Tool inventory') { "
        "throw 'tampered inventory was accepted or failed at the wrong boundary' }; "
        "if ($script:processExecuted) { throw 'inventory check executed a process' }; "
        "'tampered-inventory-rejected'"
    )

    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "tampered-inventory-rejected"


def test_setup_rejects_tampered_dll_before_authenticode_or_tool_execution(
    tmp_path: Path,
) -> None:
    staging_root = tmp_path / "staging"
    raw_root = staging_root / "extract-test-tool" / "portable"
    raw_bin = raw_root / "bin"
    raw_bin.mkdir(parents=True)
    expected_executable = b"tool"
    expected_dll = b"dll!"
    (raw_bin / "tool.exe").write_bytes(expected_executable)
    (raw_bin / "library.dll").write_bytes(b"dLl!")
    executable_sha = hashlib.sha256(expected_executable).hexdigest()
    dll_sha = hashlib.sha256(expected_dll).hexdigest()
    command = (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "$script:authenticodeReached = $false; "
        "function Assert-AuthenticodeAsset { $script:authenticodeReached = $true; "
        "throw 'tool trust check was reached' }; "
        "$tool = [pscustomobject]@{ entrypoint = 'bin/tool.exe'; "
        "authenticode = [pscustomobject]@{ required = $false; publishers = @() }; "
        "installedFiles = [pscustomobject]@{ "
        f"'bin/tool.exe' = [pscustomobject]@{{ size = 4; sha256 = '{executable_sha}' }}; "
        f"'bin/library.dll' = [pscustomobject]@{{ size = 4; sha256 = '{dll_sha}' }} "
        "} }; "
        "$failure = $null; try { Move-FlattenedTool "
        f"-StagingRoot {powershell_literal(staging_root)} "
        f"-RawRoot {powershell_literal(staging_root / 'extract-test-tool')} "
        "-ToolKey 'test-tool' -ToolLock $tool | Out-Null } catch { $failure = $_ }; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'Tool inventory') { "
        "throw 'tampered DLL was accepted or failed after the inventory boundary' }; "
        "if ($script:authenticodeReached) { throw 'tool trust check ran after tampered DLL' }; "
        "'tampered-dll-stopped-before-execution'"
    )

    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "tampered-dll-stopped-before-execution"


def test_setup_refuses_to_publish_or_create_a_tool_root_without_verifier(
    tmp_path: Path,
) -> None:
    tool_root = tmp_path / "tool-root"
    unavailable_verifier = tmp_path / "missing-verifier.ps1"
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "function Invoke-WebRequest { throw 'network sentinel was called' }; "
        "Invoke-PetToolchainSetup "
        f"-ToolRoot {powershell_literal(tool_root)} "
        f"-LockPath {powershell_literal(LOCK_PATH)} "
        f"-RequirementsPath {powershell_literal(MEDIA_LOCK)} "
        f"-QtPython {powershell_literal(Path(sys.executable))} "
        f"-VerifierPath {powershell_literal(unavailable_verifier)}"
    )

    assert result.returncode != 0
    assert "verification script is unavailable" in (result.stdout + result.stderr).casefold()
    assert not tool_root.exists()


def test_setup_library_can_be_dot_sourced_without_running_the_installer() -> None:
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "'setup-library-loaded'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "setup-library-loaded"


def write_tiny_model_lock_fixture(tmp_path: Path) -> tuple[Path, dict[str, bytes]]:
    payloads = {
        "isnet-anime": b"tiny-isnet-anime-model\n",
        "u2net_human_seg": b"tiny-u2net-human-seg-model\n",
    }
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    lock["extractor"]["size"] = len(TINY_EXTRACTOR_PAYLOAD)
    lock["extractor"]["sha256"] = hashlib.sha256(TINY_EXTRACTOR_PAYLOAD).hexdigest()
    for model_key, payload in payloads.items():
        lock["models"][model_key]["size"] = len(payload)
        lock["models"][model_key]["sha256"] = hashlib.sha256(payload).hexdigest()

    lock_path = tmp_path / "tiny-models.lock.json"
    lock_path.write_text(json.dumps(lock), encoding="utf-8")
    return lock_path, payloads


def tiny_lock_download_stub(lock_path: Path, model_payloads: dict[str, bytes]) -> str:
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    payloads_by_asset = [(lock["extractor"], TINY_EXTRACTOR_PAYLOAD)] + [
        (lock["models"][model_key], model_payloads[model_key])
        for model_key in ("isnet-anime", "u2net_human_seg")
    ]
    cases = []
    for index, (asset, payload) in enumerate(payloads_by_asset):
        keyword = "if" if index == 0 else "elseif"
        encoded_payload = base64.b64encode(payload).decode("ascii")
        cases.append(
            f"{keyword} ($Uri -ceq {powershell_literal(asset['url'])}) {{ "
            f"[System.Convert]::FromBase64String('{encoded_payload}') }}"
        )

    return (
        "function Invoke-ExplicitHttpsDownload { param($Uri, $OutFile) "
        "$bytes = "
        + " ".join(cases)
        + " else { throw ('unexpected offline download: ' + $Uri) }; "
        "[System.IO.File]::WriteAllBytes($OutFile, $bytes) }; "
    )


def test_setup_copies_two_lock_valid_tiny_models_with_real_digest_gate(
    tmp_path: Path,
) -> None:
    lock_path, payloads = write_tiny_model_lock_fixture(tmp_path)
    staging_root = tmp_path / "staging"
    downloads_root = tmp_path / "downloads"

    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$stagingRoot = {powershell_literal(staging_root)}; "
        f"$downloadsRoot = {powershell_literal(downloads_root)}; "
        f"$lockPath = {powershell_literal(lock_path)}; "
        "[System.IO.Directory]::CreateDirectory($stagingRoot) | Out-Null; "
        "[System.IO.Directory]::CreateDirectory($downloadsRoot) | Out-Null; "
        "function Invoke-WebRequest { throw 'network sentinel was called' }; "
        f"{tiny_lock_download_stub(lock_path, payloads)}"
        "$lock = Read-PetToolchainLock -LockPath $lockPath; "
        "$entrypoints = Copy-LockedModels -StagingRoot $stagingRoot "
        "-DownloadsRoot $downloadsRoot -Models $lock.models; "
        "if (@($entrypoints.Keys).Count -ne 2) { throw 'model entrypoint count was wrong' }; "
        "if ($entrypoints['isnet-anime'] -cne 'models/isnet-anime.onnx') { "
        "throw 'isnet model entrypoint was wrong' }; "
        "if ($entrypoints['u2net_human_seg'] -cne 'models/u2net_human_seg.onnx') { "
        "throw 'u2net model entrypoint was wrong' }; "
        "'locked-model-copy-complete'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "locked-model-copy-complete"
    expected_files = {
        "isnet-anime.onnx": payloads["isnet-anime"],
        "u2net_human_seg.onnx": payloads["u2net_human_seg"],
    }
    models_root = staging_root / "models"
    assert {
        path.relative_to(models_root).as_posix()
        for path in models_root.rglob("*")
        if path.is_file()
    } == set(expected_files)
    for file_name, payload in expected_files.items():
        copied = models_root / file_name
        assert copied.read_bytes() == payload
        assert copied.stat().st_size == len(payload)
        assert hashlib.sha256(copied.read_bytes()).hexdigest() == hashlib.sha256(
            payload
        ).hexdigest()


def test_setup_model_copy_does_not_reintroduce_ambiguous_getfilename_replace_call() -> None:
    source = SETUP_SCRIPT.read_text(encoding="utf-8")
    copy_function = source.split("function Copy-LockedModels {", 1)[1].split(
        "function Write-Utf8FileAndFlush {", 1
    )[0]
    ambiguous_call = re.compile(
        r"\[System\.IO\.Path\]::GetFileName\(\s*(?:\(\s*)*\[string\]"
        r"\s*\$modelLock\.entrypoint\s*(?:\)\s*)*-replace\s*[^,\r\n]+,"
    )

    assert re.search(
        r"\$normalisedEntrypoint\s*=\s*\(\s*\[string\]"
        r"\s*\$modelLock\.entrypoint\s*\)\s*-replace\b",
        copy_function,
    ) is not None
    assert re.search(
        r"\[System\.IO\.Path\]::GetFileName\(\s*\$normalisedEntrypoint\s*\)",
        copy_function,
    ) is not None
    for legacy_variant in (
        "[System.IO.Path]::GetFileName(([string]$modelLock.entrypoint) -replace '/', '\\\\')",
        '[System.IO.Path]::GetFileName( ( [string] $modelLock.entrypoint ) -replace "/", "\\\\" )',
    ):
        assert ambiguous_call.search(legacy_variant) is not None
    assert ambiguous_call.search(copy_function) is None


def offline_production_wiring_harness(
    *, tool_root: Path, lock_path: Path, model_payloads: dict[str, bytes]
) -> str:
    return (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$root = {powershell_literal(tool_root)}; "
        f"$lockPath = {powershell_literal(lock_path)}; "
        f"$requirementsPath = {powershell_literal(MEDIA_LOCK)}; "
        "$script:expectedRoot = [System.IO.Path]::GetFullPath($root); "
        "$script:verificationCalls = @(); "
        "$qtPython = Join-Path (Split-Path -Parent $root) 'offline-qt-python.exe'; "
        "[System.IO.File]::WriteAllText($qtPython, 'offline Qt Python'); "
        "$verifier = Join-Path (Split-Path -Parent $root) 'offline-verifier.ps1'; "
        "[System.IO.File]::WriteAllText($verifier, ''); "
        "function Invoke-WebRequest { throw 'network sentinel was called' }; "
        f"{tiny_lock_download_stub(lock_path, model_payloads)}"
        "function Assert-ExtractorVersion { param($ExtractorPath, $ExtractorLock) }; "
        "function Install-LockedTool { param($StagingRoot, $DownloadsRoot, $ToolKey, $ToolLock, $ExtractorPath) "
        "$toolRoot = Join-Path $StagingRoot ('tools\\' + $ToolKey); "
        "[System.IO.Directory]::CreateDirectory($toolRoot) | Out-Null; "
        "$relative = if ($ToolKey -ceq 'imagemagick') { 'magick.exe' } "
        "elseif ($ToolKey -ceq 'ffmpeg') { 'bin\\ffmpeg.exe' } "
        "elseif ($ToolKey -ceq 'libwebp') { 'bin\\cwebp.exe' } "
        "else { 'rife-ncnn-vulkan.exe' }; "
        "$entry = Join-Path $toolRoot $relative; "
        "[System.IO.Directory]::CreateDirectory((Split-Path -Parent $entry)) | Out-Null; "
        "[System.IO.File]::WriteAllText($entry, $ToolKey); return $entry }; "
        "function Install-LockedPython { param($StagingRoot, $RequirementsPath, $WheelCache, $PythonRuntime) "
        "return [pscustomobject]@{ Interpreter = (Join-Path $StagingRoot 'python\\Scripts\\python.exe'); "
        "Freeze = @('example==1'); fileCount = 42; treeSha256 = ('a' * 64); "
        "RuntimeVersion = 'Python 3.12.10'; RuntimePublisher = 'CN=Python Software Foundation, "
        "O=Python Software Foundation, L=Beaverton, S=Oregon, C=US' } }; "
        "function Invoke-CheckedProcess { param( "
        "[Parameter(Mandatory)][string]$FilePath, [string[]]$ArgumentList = @(), "
        "[int]$TimeoutSeconds, [int[]]$ExpectedExitCode = @(0), [string]$WorkingDirectory = '', "
        "[hashtable]$Environment = @{}, [switch]$CleanEnvironment) "
        "if ($TimeoutSeconds -ne 1800) { throw 'verifier timeout was not preserved' }; "
        "if ($CleanEnvironment) { throw 'verifier unexpectedly requested a clean process environment' }; "
        "$fileIndex = [array]::IndexOf([string[]]$ArgumentList, '-File'); "
        "$toolRootIndex = [array]::IndexOf([string[]]$ArgumentList, '-ToolRoot'); "
        "$candidateIndex = [array]::IndexOf([string[]]$ArgumentList, '-CandidateRoot'); "
        "if ($fileIndex -lt 0 -or $toolRootIndex -lt 0 -or $candidateIndex -lt 0) { "
        "throw 'verification invocation omitted a required boundary argument' }; "
        "if ($ArgumentList[$fileIndex + 1] -cne $verifier) { throw 'wrong verifier path' }; "
        "if ($ArgumentList[$toolRootIndex + 1] -cne $script:expectedRoot) { "
        "throw 'verifier did not receive the canonical ToolRoot' }; "
        "if ($ArgumentList -notcontains '-NoCurrentPointer') { throw 'verifier read the current pointer' }; "
        "$script:verificationCalls += [pscustomobject]@{ "
        "ToolRoot = [string]$ArgumentList[$toolRootIndex + 1]; "
        "CandidateRoot = [string]$ArgumentList[$candidateIndex + 1] }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = ''; StdErr = '' } }; "
        "$digest = Get-LockDigest -LockPath $lockPath -RequirementsPath $requirementsPath; "
        "$versionPath = Join-Path $root ('versions\\' + $digest); "
        "Invoke-PetToolchainSetup -ToolRoot $root -LockPath $lockPath "
        "-RequirementsPath $requirementsPath -QtPython $qtPython -VerifierPath $verifier; "
        "if (@($script:verificationCalls).Count -ne 2) { throw 'verifier was not called twice' }; "
        "$firstCandidate = [System.IO.Path]::GetFullPath([string]$script:verificationCalls[0].CandidateRoot); "
        "$secondCandidate = [System.IO.Path]::GetFullPath([string]$script:verificationCalls[1].CandidateRoot); "
        "if ((Split-Path -Parent $firstCandidate) -cne $script:expectedRoot -or "
        "[System.IO.Path]::GetFileName($firstCandidate) -notlike 'staging-*') { "
        "throw 'first verifier candidate was not the staging root' }; "
        "if ($secondCandidate -cne [System.IO.Path]::GetFullPath($versionPath)) { "
        "throw 'second verifier candidate was not the published version root' }; "
        "if (@($script:verificationCalls | Where-Object { $_.ToolRoot -cne $script:expectedRoot }).Count -ne 0) { "
        "throw 'verifier ToolRoot changed between boundaries' }; "
        "'offline-production-wiring-complete'"
    )


def test_setup_offline_production_wiring_copies_models_and_publishes_atomically(
    short_local_tmp_path: Path,
) -> None:
    lock_path, payloads = write_tiny_model_lock_fixture(short_local_tmp_path)
    tool_root = short_local_tmp_path / "offline-tool-root"

    result = run_setup_script(
        offline_production_wiring_harness(
            tool_root=tool_root, lock_path=lock_path, model_payloads=payloads
        )
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().endswith("offline-production-wiring-complete")
    digest = hashlib.sha256(lock_path.read_bytes() + MEDIA_LOCK.read_bytes()).hexdigest()
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    expected_cache_files = {
        f"{asset['sha256']}-{PurePosixPath(urlparse(asset['url']).path).name}"
        for asset in (lock["extractor"], *lock["models"].values())
    }
    downloads_root = tool_root / "downloads"
    assert {
        path.name
        for path in downloads_root.iterdir()
        if path.is_file() and not path.name.endswith(".lock")
    } == expected_cache_files
    partial_download = re.compile(r"\.partial\.[0-9a-f]{32}$")
    assert not [
        path.relative_to(tool_root).as_posix()
        for path in tool_root.rglob("*")
        if partial_download.search(path.name)
    ]
    version_root = tool_root / "versions" / digest
    manifest = json.loads((version_root / "installed.json").read_text(encoding="utf-8"))
    assert manifest["assets"]["tools"] == {
        tool_key: {
            "size": lock["tools"][tool_key]["size"],
            "sha256": lock["tools"][tool_key]["sha256"],
        }
        for tool_key in ("ffmpeg", "imagemagick", "libwebp", "rife")
    }
    assert manifest["entrypoints"]["tools"] == {
        "ffmpeg": "tools/ffmpeg/bin/ffmpeg.exe",
        "imagemagick": "tools/imagemagick/magick.exe",
        "libwebp": "tools/libwebp/bin/cwebp.exe",
        "rife": "tools/rife/rife-ncnn-vulkan.exe",
    }
    expected_model_records = {
        model_key: {
            "size": len(payload),
            "sha256": hashlib.sha256(payload).hexdigest(),
        }
        for model_key, payload in payloads.items()
    }
    assert manifest["assets"]["models"] == expected_model_records
    assert manifest["entrypoints"]["models"] == {
        "isnet-anime": "models/isnet-anime.onnx",
        "u2net_human_seg": "models/u2net_human_seg.onnx",
    }
    expected_files = {
        "isnet-anime.onnx": payloads["isnet-anime"],
        "u2net_human_seg.onnx": payloads["u2net_human_seg"],
    }
    models_root = version_root / "models"
    assert {
        path.relative_to(models_root).as_posix()
        for path in models_root.rglob("*")
        if path.is_file()
    } == set(expected_files)
    for file_name, payload in expected_files.items():
        copied = models_root / file_name
        assert copied.read_bytes() == payload
        assert copied.stat().st_size == len(payload)
        assert hashlib.sha256(copied.read_bytes()).hexdigest() == hashlib.sha256(
            payload
        ).hexdigest()

    pointer = json.loads((tool_root / "current.json").read_text(encoding="utf-8"))
    assert pointer == {"lockDigest": digest, "version": f"versions/{digest}"}
    assert (tool_root / pointer["version"]).is_dir()
    residue = [
        path.relative_to(tool_root).as_posix()
        for path in tool_root.rglob("*")
        if path.name == "verify"
        or path.name.startswith("staging-")
        or path.name.startswith("verification")
        or partial_download.search(path.name)
        or path.name.startswith("current.json.tmp")
    ]
    assert not residue


def test_setup_accepts_a_genuinely_disjoint_tool_root(tmp_path: Path) -> None:
    candidate = tmp_path / "disjoint-tool-root"
    result = run_setup_script(
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        "Assert-SafeToolRoot "
        f"-Candidate {powershell_literal(candidate)} "
        f"-RepositoryRoot {powershell_literal(REPO_ROOT)}"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().casefold() == str(candidate).casefold()


def test_setup_rejects_tool_root_overlapping_protected_roots() -> None:
    command = (
        ". "
        f"{powershell_literal(SETUP_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$repo = {powershell_literal(REPO_ROOT)}; "
        "$install = Join-Path $env:LOCALAPPDATA 'Programs\\DesktopCompanion'; "
        "$pets = Join-Path $env:APPDATA 'DesktopCompanion\\pets'; "
        "$candidates = @("
        "(Split-Path -Parent $repo), $repo, (Join-Path $repo 'nested'), "
        "(Join-Path $repo '.venv'), (Join-Path $repo '.venv\\nested'), "
        "(Split-Path -Parent $install), $install, (Join-Path $install 'resources\\pets'), "
        "(Join-Path $install 'resources\\pets\\nested'), (Split-Path -Parent $pets), "
        "$pets, (Join-Path $pets 'nested')"
        "); "
        "foreach ($candidate in $candidates) { "
        "try { Assert-SafeToolRoot -Candidate $candidate -RepositoryRoot $repo | Out-Null; "
        "throw ('accepted protected root: ' + $candidate) } "
        "catch { if ($_.Exception.Message -like 'accepted protected root:*') { throw }; "
        "if ($_.Exception.Message -notlike 'Refusing unsafe tool root:*') { throw } } }; "
        "'protected-roots-rejected'"
    )
    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "protected-roots-rejected"


def powershell_utf8_literal(value: str) -> str:
    encoded = base64.b64encode(value.encode("utf-8")).decode("ascii")
    return (
        "([System.Text.Encoding]::UTF8.GetString("
        f"[System.Convert]::FromBase64String('{encoded}')))"
    )


def test_seven_zip_listing_rejects_a_second_separator() -> None:
    listing = """\
Path = locked.7z
Type = 7z
----------
Path = safe.txt
Size = 1

----------
Path = replacement.txt
Size = 1
"""
    result = run_common_script(
        "ConvertFrom-SevenZipTechnicalListing "
        f"-Output {powershell_utf8_literal(listing)} | Out-Null"
    )

    assert result.returncode != 0
    assert "separator" in (result.stdout + result.stderr).casefold()


def test_seven_zip_listing_rejects_a_bare_carriage_return_path_injection() -> None:
    listing = """\
Path = locked.7z
Type = 7z
----------
Path = safe.txt\rPath = replacement.txt
Size = 1
"""
    result = run_common_script(
        "ConvertFrom-SevenZipTechnicalListing "
        f"-Output {powershell_utf8_literal(listing)} | Out-Null"
    )

    assert result.returncode != 0
    assert "control" in (result.stdout + result.stderr).casefold()


def test_seven_zip_listing_rejects_a_duplicate_path_newline_injection() -> None:
    listing = """\
Path = locked.7z
Type = 7z
----------
Path = safe.txt
Path = replacement.txt
Size = 1
"""
    result = run_common_script(
        "ConvertFrom-SevenZipTechnicalListing "
        f"-Output {powershell_utf8_literal(listing)} | Out-Null"
    )

    assert result.returncode != 0
    assert "invalid structured" in (result.stdout + result.stderr).casefold()


def test_seven_zip_listing_excludes_the_archive_header_from_entries() -> None:
    listing = """\
Path = locked.7z
Type = 7z
Physical Size = 1
----------
Path = safe.txt
Size = 1
"""
    result = run_common_script(
        "$records = @(ConvertFrom-SevenZipTechnicalListing "
        f"-Output {powershell_utf8_literal(listing)}); "
        "$records | ConvertTo-Json -Compress"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == {"Path": "safe.txt", "Size": "1"}


def test_fake_7zr_listing_never_treats_the_archive_header_as_an_entry(
    tmp_path: Path,
) -> None:
    archive = tmp_path / "locked.7z"
    extractor = tmp_path / "fake-7zr.cmd"
    archive.write_bytes(b"not parsed by the fake extractor")
    extractor.write_text(
        "@echo off\r\n"
        "echo Path = C:\\locked.7z\r\n"
        "echo Type = 7z\r\n"
        "echo ----------\r\n"
        "echo Path = safe.txt\r\n"
        "echo Size = 1\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )
    result = run_common_script(
        "Assert-SafeArchiveEntries "
        f"-ArchivePath {powershell_literal(archive)} -ArchiveType SevenZip "
        f"-SevenZipPath {powershell_literal(extractor)}"
    )

    assert result.returncode == 0, result.stdout + result.stderr


def test_fake_7zr_listing_rejects_a_second_entry_separator(tmp_path: Path) -> None:
    archive = tmp_path / "locked.7z"
    extractor = tmp_path / "fake-7zr.cmd"
    archive.write_bytes(b"not parsed by the fake extractor")
    extractor.write_text(
        "@echo off\r\n"
        "echo Path = locked.7z\r\n"
        "echo Type = 7z\r\n"
        "echo ----------\r\n"
        "echo Path = safe.txt\r\n"
        "echo Size = 1\r\n"
        "echo ----------\r\n"
        "echo Path = replacement.txt\r\n"
        "exit /b 0\r\n",
        encoding="utf-8",
    )
    result = run_common_script(
        "Assert-SafeArchiveEntries "
        f"-ArchivePath {powershell_literal(archive)} -ArchiveType SevenZip "
        f"-SevenZipPath {powershell_literal(extractor)}"
    )

    assert result.returncode != 0
    assert "separator" in (result.stdout + result.stderr).casefold()

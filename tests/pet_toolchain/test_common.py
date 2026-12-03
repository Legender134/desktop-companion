from __future__ import annotations

import base64
import hashlib
from importlib.util import find_spec
import json
from pathlib import Path
import stat
import subprocess
import sys
import time
import zipfile

import pytest

from .support import (
    COMMON_SCRIPT,
    LOCK_PATH,
    REPO_ROOT,
    SETUP_SCRIPT,
    VERIFY_SCRIPT,
    powershell,
    powershell_literal,
    run_common_script,
    run_setup_script,
)

def test_common_script_accepts_locked_rife_tool_and_model_directory() -> None:
    result = run_common_script(
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        "$lock.tools.rife.modelDirectory"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "rife-anime"


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("missing", "missing: pythonruntime"),
        ("keys", "invalid keys for python runtime"),
        ("executable", "python runtime executable must be a safe filename"),
        ("regex", "invalid python runtime versionregex"),
        ("authenticode", "invalid keys for python runtime authenticode"),
        ("auth_required", "invalid python runtime authenticode requirement"),
        ("auth_publishers", "missing python runtime authenticode publisher"),
    ],
)
def test_common_script_rejects_invalid_python_runtime_policy(
    tmp_path: Path, case: str, expected: str
) -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    runtime = manifest["pythonRuntime"]
    if case == "missing":
        del manifest["pythonRuntime"]
    elif case == "keys":
        runtime["unexpected"] = True
    elif case == "executable":
        runtime["executable"] = "Scripts/python.exe"
    elif case == "regex":
        runtime["versionRegex"] = "(unclosed"
    elif case == "authenticode":
        runtime["authenticode"]["unexpected"] = True
    elif case == "auth_required":
        runtime["authenticode"]["required"] = "true"
    elif case == "auth_publishers":
        runtime["authenticode"]["publishers"] = []
    else:
        raise AssertionError(f"Unexpected test case: {case}")

    lock_path = tmp_path / f"invalid-python-runtime-{case}.lock.json"
    lock_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = run_common_script(
        "Read-PetToolchainLock "
        f"-LockPath {powershell_literal(lock_path)} | Out-Null"
    )

    assert result.returncode != 0
    assert expected in (result.stdout + result.stderr).casefold()


def expected_tree_inventory(files: dict[str, bytes]) -> dict[str, object]:
    digest = hashlib.sha256()
    for relative_path in sorted(files):
        content = files[relative_path]
        digest.update(relative_path.encode("utf-8"))
        digest.update(b"\0")
        digest.update(str(len(content)).encode("ascii"))
        digest.update(b"\0")
        digest.update(hashlib.sha256(content).hexdigest().encode("ascii"))
        digest.update(b"\n")
    return {"fileCount": len(files), "treeSha256": digest.hexdigest()}


def test_common_script_reports_a_deterministic_regular_file_tree_inventory(
    tmp_path: Path,
) -> None:
    files = {
        "z-last.txt": b"last",
        "nested/a-first.bin": b"first",
        "nested/deeper/third.dat": b"third",
    }
    for relative_path, content in files.items():
        target = tmp_path / relative_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(content)

    result = run_common_script(
        "Get-DeterministicTreeInventory "
        f"-Root {powershell_literal(tmp_path)} | ConvertTo-Json -Compress"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert json.loads(result.stdout) == expected_tree_inventory(files)


def test_common_tree_inventory_rejects_a_reparse_point(tmp_path: Path) -> None:
    root = tmp_path / "tree"
    outside = tmp_path / "outside"
    root.mkdir()
    outside.mkdir()
    command = (
        "New-Item -ItemType Junction "
        f"-Path {powershell_literal(root / 'linked')} -Target {powershell_literal(outside)} | Out-Null; "
        "$failure = $null; try { Get-DeterministicTreeInventory "
        f"-Root {powershell_literal(root)} | Out-Null }} catch {{ $failure = $_ }}; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'reparse') { "
        "throw 'tree inventory accepted a reparse point' }; "
        "'tree-reparse-rejected'"
    )

    result = run_common_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "tree-reparse-rejected"


def test_common_checked_process_supports_an_explicit_environment() -> None:
    command = (
        "$hostPath = Join-Path $PSHOME 'pwsh.exe'; "
        "if (-not (Test-Path -LiteralPath $hostPath -PathType Leaf)) { "
        "$hostPath = Join-Path $PSHOME 'powershell.exe' }; "
        "$details = Invoke-CheckedProcess -FilePath $hostPath "
        "-ArgumentList @('-NoLogo', '-NoProfile', '-NonInteractive', '-Command', '$env:PET_TOOLCHAIN_ENV_TEST') "
        "-Environment @{ PET_TOOLCHAIN_ENV_TEST = 'isolated-value' }; "
        "if ($details.StdOut.Trim() -cne 'isolated-value') { throw 'checked process did not receive its environment' }; "
        "'checked-process-environment-passed'"
    )

    result = run_common_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "checked-process-environment-passed"


def test_common_clean_process_environment_blocks_python_and_pip_parent_injection(
    tmp_path: Path,
) -> None:
    pip_python = Path(sys.executable if find_spec("pip") else sys._base_executable)
    attacker_site = tmp_path / "attacker-site"
    marker = tmp_path / "sitecustomize-ran.txt"
    outside = tmp_path / "outside-pip-target"
    attacker_config = tmp_path / "attacker-pip.ini"
    attacker_site.mkdir()
    attacker_config.write_text("[global]\ntarget = ignored\n", encoding="utf-8")
    (attacker_site / "sitecustomize.py").write_text(
        "import os\nfrom pathlib import Path\nPath(os.environ['PET_MARKER']).write_text('injected')\n",
        encoding="utf-8",
    )
    python_code = (
        "import json, os; "
        "print(json.dumps({name: os.environ.get(name) for name in "
        "('PYTHONPATH', 'PIP_TARGET', 'PIP_CONFIG_FILE', 'PATH', 'SystemRoot', 'TEMP')}))"
    )
    command = (
        f"$python = {powershell_literal(Path(sys.executable))}; "
        "$details = Invoke-CheckedProcess -FilePath $python "
        f"-ArgumentList @('-c', {powershell_literal(python_code)}) -CleanEnvironment "
        f"-Environment @{{ PET_MARKER = {powershell_literal(marker)} }}; "
        "$state = $details.StdOut | ConvertFrom-Json; "
        "if ($null -ne $state.PYTHONPATH -or $null -ne $state.PIP_TARGET -or $null -ne $state.PIP_CONFIG_FILE -or $null -ne $state.PATH) { "
        "throw 'clean process inherited Python or pip injection' }; "
        "if ([string]::IsNullOrWhiteSpace($state.SystemRoot) -or [string]::IsNullOrWhiteSpace($state.TEMP)) { "
        "throw 'clean process lost required Windows environment variables' }; "
        f"$pip = Invoke-CheckedProcess -FilePath {powershell_literal(pip_python)} "
        "-ArgumentList @('-I', '-m', 'pip', '--isolated', 'config', 'debug') -CleanEnvironment "
        "-Environment @{ PIP_CONFIG_FILE = 'NUL'; PYTHONDONTWRITEBYTECODE = '1'; PYTHONNOUSERSITE = '1' }; "
        f"if ($pip.StdOut.Contains({powershell_literal(str(attacker_config))}) -or $pip.StdOut.Contains({powershell_literal(str(outside))})) {{ "
        "throw 'isolated pip read attacker configuration' }; "
        "'clean-python-environment-passed'"
    )

    result = run_common_script(
        command,
        environment={
            "PYTHONPATH": str(attacker_site),
            "PIP_TARGET": str(outside),
            "PIP_CONFIG_FILE": str(attacker_config),
        },
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "clean-python-environment-passed"
    assert not marker.exists()
    assert not outside.exists()


@pytest.mark.parametrize(
    ("stdout", "stderr"),
    [
        ("7-Zip (r) 26.02 (x86) : Igor Pavlov : Public domain : 2026-06-25\n", ""),
        ("\r\n7-Zip (r) 26.02 (x86) : Igor Pavlov : Public domain : 2026-06-25\r\n", ""),
        ("", "7-Zip (r) 26.02 (x86) : Igor Pavlov : Public domain : 2026-06-25\r"),
    ],
)
def test_common_version_match_normalizes_all_windows_newline_forms(
    stdout: str, stderr: str
) -> None:
    result = run_common_script(
        "$matched = Get-LockedVersionOutputMatch "
        "-StdOut " + powershell_literal(stdout) + " -StdErr " + powershell_literal(stderr) + " "
        "-VersionRegex '^7-Zip \\(r\\) 26\\.02 \\(x86\\) : Igor Pavlov : Public domain : 2026-06-25$' "
        "-FailureMessage 'locked version was not reported'; "
        "if ($matched -cne '7-Zip (r) 26.02 (x86) : Igor Pavlov : Public domain : 2026-06-25') { "
        "throw ('normalized match changed: ' + $matched) }; "
        "'normalized-version-match-passed'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "normalized-version-match-passed"


def test_common_version_match_rejects_empty_and_nonmatching_output() -> None:
    result = run_common_script(
        "$emptyFailure = $null; try { Get-LockedVersionOutputMatch -StdOut $null -StdErr $null "
        "-VersionRegex '^Python 3\\.12\\.\\d+$' -FailureMessage 'empty locked version' | Out-Null } "
        "catch { $emptyFailure = $_ }; "
        "if ($null -eq $emptyFailure -or $emptyFailure.Exception.Message -cne 'empty locked version') { "
        "throw 'empty version output was accepted' }; "
        "$mismatchFailure = $null; try { Get-LockedVersionOutputMatch -StdOut 'Python 3.11.9' -StdErr '' "
        "-VersionRegex '^Python 3\\.12\\.\\d+$' -FailureMessage 'mismatched locked version' | Out-Null } "
        "catch { $mismatchFailure = $_ }; "
        "if ($null -eq $mismatchFailure -or $mismatchFailure.Exception.Message -cne 'mismatched locked version') { "
        "throw 'nonmatching version output was accepted' }; "
        "'empty-and-nonmatching-version-rejected'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "empty-and-nonmatching-version-rejected"


def test_setup_scripts_have_no_machine_wide_mutation_or_archive_fallback() -> None:
    common_source = COMMON_SCRIPT.read_text(encoding="utf-8").casefold()
    setup_source = SETUP_SCRIPT.read_text(encoding="utf-8").casefold()
    source = common_source + "\n" + setup_source

    forbidden = (
        "setenvironmentvariable",
        "setx ",
        "new-itemproperty",
        "set-itemproperty",
        "program files",
        "\\.venv",
        "tar.exe",
        "7z.exe",
    )
    assert all(token not in source for token in forbidden)
    assert "open-verifiedasset -asset $lock.extractor" in setup_source


@pytest.mark.parametrize("relative_path", ["..\\escape", "C:\\escape", "\\escape"])
def test_common_script_rejects_paths_outside_the_containing_root(
    tmp_path: Path, relative_path: str
) -> None:
    result = run_common_script(
        "Resolve-ContainedPath "
        f"-Root {powershell_literal(tmp_path)} "
        f"-RelativePath {powershell_literal(relative_path)}"
    )

    assert result.returncode != 0
    assert "escapes tool root" in (result.stdout + result.stderr).casefold()


def test_common_script_rejects_zip_path_escape_before_extraction(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "path-escape.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("../outside.txt", "not extracted")

    result = run_common_script(
        "Assert-SafeArchiveEntries "
        f"-ArchivePath {powershell_literal(archive_path)} -ArchiveType Zip"
    )

    assert result.returncode != 0
    assert "unsafe archive path" in (result.stdout + result.stderr).casefold()
    assert not (tmp_path.parent / "outside.txt").exists()


def test_common_script_rejects_zip_alternate_data_stream_name(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "alternate-data-stream.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("safe.txt:metadata", "not extracted")

    result = run_common_script(
        "Assert-SafeArchiveEntries "
        f"-ArchivePath {powershell_literal(archive_path)} -ArchiveType Zip"
    )

    assert result.returncode != 0
    assert "unsafe archive path" in (result.stdout + result.stderr).casefold()


def test_common_script_rejects_zip_windows_device_name(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "device-name.zip"
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr("CON", "not extracted")

    result = run_common_script(
        "Assert-SafeArchiveEntries "
        f"-ArchivePath {powershell_literal(archive_path)} -ArchiveType Zip"
    )

    assert result.returncode != 0
    assert "unsafe archive path" in (result.stdout + result.stderr).casefold()


def test_common_script_rejects_symbolic_link_zip_entry_before_extraction(
    tmp_path: Path,
) -> None:
    archive_path = tmp_path / "symlink.zip"
    link_entry = zipfile.ZipInfo("link")
    link_entry.create_system = 3
    link_entry.external_attr = (stat.S_IFLNK | 0o777) << 16
    with zipfile.ZipFile(archive_path, "w") as archive:
        archive.writestr(link_entry, "target")

    result = run_common_script(
        "Assert-SafeArchiveEntries "
        f"-ArchivePath {powershell_literal(archive_path)} -ArchiveType Zip"
    )

    assert result.returncode != 0
    assert "unsafe archive link metadata" in (result.stdout + result.stderr).casefold()


def test_common_script_requires_the_locked_extractor_record(tmp_path: Path) -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    del manifest["extractor"]
    lock_path = tmp_path / "missing-extractor.lock.json"
    lock_path.write_text(json.dumps(manifest), encoding="utf-8")

    result = run_common_script(
        "Read-PetToolchainLock "
        f"-LockPath {powershell_literal(lock_path)} | Out-Null"
    )

    assert result.returncode != 0
    assert "extractor" in (result.stdout + result.stderr).casefold()


@pytest.mark.parametrize(
    ("case", "expected"),
    [
        ("missing", "missing: installedfiles"),
        ("empty", "installed file inventory must not be empty"),
        ("backslash", "must use forward slashes"),
        ("entrypoint", "entrypoint must be listed in installedfiles"),
        ("probe_entrypoint", "probe entrypoint must be listed in installedfiles"),
        ("record_keys", "invalid keys for installed file"),
        ("record_size", "invalid installed file size"),
    ],
)
def test_common_script_rejects_invalid_tool_installed_file_inventory(
    tmp_path: Path, case: str, expected: str
) -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    tool = manifest["tools"]["ffmpeg"]
    installed_files = tool["installedFiles"]

    if case == "missing":
        del tool["installedFiles"]
    elif case == "empty":
        tool["installedFiles"] = {}
    elif case == "backslash":
        record = installed_files.pop("bin/ffmpeg.exe")
        installed_files["bin\\ffmpeg.exe"] = record
    elif case == "entrypoint":
        del installed_files[tool["entrypoint"]]
    elif case == "probe_entrypoint":
        del installed_files[tool["probeEntrypoint"]]
    elif case == "record_keys":
        installed_files["bin/ffmpeg.exe"]["unexpected"] = True
    elif case == "record_size":
        installed_files["bin/ffmpeg.exe"]["size"] = 0
    else:
        raise AssertionError(f"Unexpected test case: {case}")

    lock_path = tmp_path / f"invalid-installed-files-{case}.lock.json"
    lock_path.write_text(json.dumps(manifest), encoding="utf-8")
    result = run_common_script(
        "Read-PetToolchainLock "
        f"-LockPath {powershell_literal(lock_path)} | Out-Null"
    )

    assert result.returncode != 0
    assert expected in (result.stdout + result.stderr).casefold()


def test_common_script_derives_content_addressed_cache_path_for_locked_extractor(
    tmp_path: Path,
) -> None:
    manifest = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    expected = tmp_path / f"{manifest['extractor']['sha256']}-7zr.exe"
    result = run_common_script(
        "$lock = Read-PetToolchainLock "
        f"-LockPath {powershell_literal(LOCK_PATH)}; "
        "Get-PetToolchainCachePath "
        f"-DownloadsRoot {powershell_literal(tmp_path)} -Asset $lock.extractor"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().casefold() == str(expected).casefold()


def test_explicit_https_redirect_rejects_a_downgrade_without_network() -> None:
    result = run_common_script(
        "$redirect = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::Redirect); "
        "$redirect.Headers.Location = [System.Uri]'http://example.invalid/asset.bin'; "
        "$request = { param($uri) return $redirect }; "
        "try { Resolve-ExplicitHttpsRedirect -InitialUri 'https://example.invalid/asset.bin' -Request $request | Out-Null } "
        "finally { $redirect.Dispose() }"
    )

    assert result.returncode != 0
    assert "must remain https" in (result.stdout + result.stderr).casefold()


def test_explicit_https_redirect_reads_real_headers_location_and_disposes_redirect(
    tmp_path: Path,
) -> None:
    result = run_common_script(
        "$redirect = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::Found); "
        "$redirect.Content = [System.Net.Http.StringContent]::new('redirect-body'); "
        "$redirect.Headers.Location = [System.Uri]'https://example.invalid/releases/final.bin'; "
        "$final = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::OK); "
        "$request = { param($uri) if ($uri.AbsoluteUri -ceq 'https://example.invalid/start.bin') { return $redirect }; return $final }; "
        "try { $resolved = Resolve-ExplicitHttpsRedirect -InitialUri 'https://example.invalid/start.bin' -Request $request; "
        "if ($resolved.FinalUri.AbsoluteUri -cne 'https://example.invalid/releases/final.bin') { throw 'absolute header location was not consumed' }; "
        "$disposed = $false; try { $redirect.Content.ReadAsStringAsync().GetAwaiter().GetResult() | Out-Null } "
        "catch [System.ObjectDisposedException] { $disposed = $true }; "
        "if (-not $disposed) { throw 'redirect response was not disposed' }; "
        "'real-header-redirect-passed' } finally { $final.Dispose() }"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "real-header-redirect-passed"


def test_explicit_https_redirect_resolves_relative_real_headers_location() -> None:
    result = run_common_script(
        "$redirect = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::TemporaryRedirect); "
        "$redirect.Headers.Location = [System.Uri]::new('../objects/final.bin', [System.UriKind]::Relative); "
        "$final = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::OK); "
        "$request = { param($uri) if ($uri.AbsoluteUri -ceq 'https://example.invalid/releases/current.bin') { return $redirect }; return $final }; "
        "try { $resolved = Resolve-ExplicitHttpsRedirect -InitialUri 'https://example.invalid/releases/current.bin' -Request $request; "
        "if ($resolved.FinalUri.AbsoluteUri -cne 'https://example.invalid/objects/final.bin') { throw 'relative header location was not resolved against current URI' }; "
        "'relative-header-redirect-passed' } finally { $final.Dispose() }"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "relative-header-redirect-passed"


def test_explicit_https_redirect_rejects_real_headers_missing_location_and_bounds_chain() -> None:
    result = run_common_script(
        "$missing = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::Found); "
        "$requestMissing = { param($uri) return $missing }; "
        "$missingFailure = $null; try { Resolve-ExplicitHttpsRedirect -InitialUri 'https://example.invalid/start.bin' -Request $requestMissing | Out-Null } catch { $missingFailure = $_ }; "
        "if ($null -eq $missingFailure -or $missingFailure.Exception.Message -notmatch 'location failure') { throw 'missing Headers.Location was accepted' }; "
        "$script:redirectRequests = 0; "
        "$requestLoop = { param($uri) $script:redirectRequests++; $response = [System.Net.Http.HttpResponseMessage]::new([System.Net.HttpStatusCode]::Found); $response.Headers.Location = [System.Uri]'https://example.invalid/again.bin'; return $response }; "
        "$loopFailure = $null; try { Resolve-ExplicitHttpsRedirect -InitialUri 'https://example.invalid/start.bin' -Request $requestLoop -MaximumRedirects 1 | Out-Null } catch { $loopFailure = $_ }; "
        "if ($null -eq $loopFailure -or $loopFailure.Exception.Message -notmatch 'redirect limit') { throw 'redirect chain was not bounded' }; "
        "if ($script:redirectRequests -ne 2) { throw 'redirect bound made an unexpected number of requests' }; "
        "'missing-and-bounded-real-headers-rejected'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "missing-and-bounded-real-headers-rejected"


def test_explicit_https_download_consumes_real_headers_location_with_fake_handler(
    tmp_path: Path,
) -> None:
    out_file = tmp_path / "partial.bin"
    out_file.write_bytes(b"placeholder")
    handler_source = """
using System;
using System.Collections.Generic;
using System.Net;
using System.Net.Http;
using System.Threading;
using System.Threading.Tasks;

public sealed class PetToolchainRedirectHandler : HttpMessageHandler
{
    public readonly List<string> Requests = new List<string>();
    private int _count;

    protected override Task<HttpResponseMessage> SendAsync(HttpRequestMessage request, CancellationToken cancellationToken)
    {
        Requests.Add(request.RequestUri.AbsoluteUri);
        if (_count++ == 0)
        {
            var redirect = new HttpResponseMessage(HttpStatusCode.Found);
            redirect.Headers.Location = new Uri("../objects/final.bin", UriKind.Relative);
            return Task.FromResult(redirect);
        }
        var final = new HttpResponseMessage(HttpStatusCode.OK);
        final.Content = new ByteArrayContent(new byte[] { 108, 111, 99, 107, 101, 100 });
        return Task.FromResult(final);
    }
}
"""
    command = (
        f"Add-Type -TypeDefinition {powershell_literal(handler_source)}; "
        "$handler = [PetToolchainRedirectHandler]::new(); "
        "try { Invoke-ExplicitHttpsDownload -Uri 'https://example.invalid/releases/start.bin' "
        f"-OutFile {powershell_literal(out_file)} -HttpMessageHandler $handler; "
        f"$bytes = [System.IO.File]::ReadAllBytes({powershell_literal(out_file)}); "
        "if ([System.Text.Encoding]::ASCII.GetString($bytes) -cne 'locked') { throw 'download did not write final response bytes' }; "
        "if ($handler.Requests.Count -ne 2 -or $handler.Requests[1] -cne 'https://example.invalid/objects/final.bin') { "
        "throw 'production download did not consume Headers.Location' }; "
        "'fake-handler-redirect-download-passed' } finally { $handler.Dispose() }"
    )

    result = run_common_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "fake-handler-redirect-download-passed"


def test_verified_asset_handle_blocks_replacement_after_hash_validation(
    tmp_path: Path,
) -> None:
    content = b"verified cache bytes"
    digest = hashlib.sha256(content).hexdigest()
    cache_path = tmp_path / f"{digest}-asset.bin"
    cache_path.write_bytes(content)
    command = (
        "$asset = [pscustomobject]@{ "
        "url = 'https://example.invalid/asset.bin'; "
        f"size = {len(content)}; sha256 = '{digest}' }}; "
        "$held = Open-VerifiedAsset -Asset $asset "
        f"-DownloadsRoot {powershell_literal(tmp_path)}; "
        "try { $blocked = $false; "
        "try { $writer = [System.IO.File]::Open($held.Path, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Write, [System.IO.FileShare]::None); $writer.Dispose() } "
        "catch [System.IO.IOException] { $blocked = $true }; "
        "if (-not $blocked) { throw 'replacement unexpectedly opened' }; "
        "if ($held.Stream.ReadByte() -ne [byte][char]'v') { throw 'unexpected held bytes' } } "
        "finally { $held.Stream.Dispose() }; "
        "'verified-asset-locked'"
    )
    result = run_common_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "verified-asset-locked"
    assert cache_path.read_bytes() == content


def test_cache_lock_serializes_same_digest_across_powershell_processes(
    tmp_path: Path,
) -> None:
    downloads = tmp_path / "downloads"
    cache_path = downloads / ("a" * 64 + "-asset.bin")
    holder_ready = tmp_path / "holder-ready"
    release_holder = tmp_path / "release-holder"
    acquired = tmp_path / "waiter-acquired"
    holder = tmp_path / "hold-cache-lock.ps1"
    waiter = tmp_path / "wait-cache-lock.ps1"
    holder.write_text(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(COMMON_SCRIPT)}; "
        f"[System.IO.Directory]::CreateDirectory({powershell_literal(downloads)}) | Out-Null; "
        "$lock = Enter-PetToolchainCacheLock "
        f"-DownloadsRoot {powershell_literal(downloads)} -CachePath {powershell_literal(cache_path)}; "
        f"[System.IO.File]::WriteAllText({powershell_literal(holder_ready)}, 'ready'); "
        f"while (-not (Test-Path -LiteralPath {powershell_literal(release_holder)})) {{ "
        "Start-Sleep -Milliseconds 50 }; $lock.Dispose()",
        encoding="utf-8",
    )
    waiter.write_text(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(COMMON_SCRIPT)}; "
        "$lock = Enter-PetToolchainCacheLock "
        f"-DownloadsRoot {powershell_literal(downloads)} -CachePath {powershell_literal(cache_path)}; "
        f"[System.IO.File]::WriteAllText({powershell_literal(acquired)}, 'acquired'); $lock.Dispose()",
        encoding="utf-8",
    )
    holder_process = subprocess.Popen(
        [powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(holder)],
        cwd=REPO_ROOT,
        text=True,
    )
    waiter_process: subprocess.Popen[str] | None = None
    try:
        deadline = time.monotonic() + 5
        while not holder_ready.exists() and time.monotonic() < deadline:
            time.sleep(0.05)
        assert holder_ready.exists(), "cache-lock holder did not start"

        waiter_process = subprocess.Popen(
            [powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(waiter)],
            cwd=REPO_ROOT,
            text=True,
        )
        time.sleep(0.4)
        assert not acquired.exists(), "same-digest cache lock was not exclusive"

        release_holder.write_text("release", encoding="utf-8")
        assert holder_process.wait(timeout=10) == 0
        assert waiter_process.wait(timeout=10) == 0
    finally:
        if holder_process.poll() is None:
            holder_process.kill()
            holder_process.wait(timeout=5)
        if waiter_process is not None and waiter_process.poll() is None:
            waiter_process.kill()
            waiter_process.wait(timeout=5)

    assert acquired.read_text(encoding="utf-8") == "acquired"


def test_corrupt_cache_hit_is_rehashed_and_replaced_before_consumption(
    tmp_path: Path,
) -> None:
    content = b"fresh locked bytes"
    digest = hashlib.sha256(content).hexdigest()
    cache_path = tmp_path / f"{digest}-asset.bin"
    cache_path.write_bytes(b"corrupt cache hit")
    content_literal = base64.b64encode(content).decode("ascii")
    command = (
        "$asset = [pscustomobject]@{ "
        "url = 'https://example.invalid/asset.bin'; "
        f"size = {len(content)}; sha256 = '{digest}' }}; "
        "function Invoke-ExplicitHttpsDownload { param($Uri, $OutFile) "
        "[System.IO.File]::WriteAllBytes($OutFile, "
        f"[System.Convert]::FromBase64String('{content_literal}')) }}; "
        "$path = Get-VerifiedDownload -Asset $asset "
        f"-DownloadsRoot {powershell_literal(tmp_path)}; "
        f"if ($path -ne {powershell_literal(cache_path)}) {{ throw 'cache path changed' }}; "
        "Assert-FileDigest -Path $path "
        f"-ExpectedSize {len(content)} -ExpectedSha256 '{digest}'; "
        "'cache-rehashed-before-consumption'"
    )

    result = run_common_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "cache-rehashed-before-consumption"
    assert cache_path.read_bytes() == content


def test_checked_process_timeout_terminates_the_entire_process_tree(
    tmp_path: Path,
) -> None:
    marker = tmp_path / "child-survived-timeout.txt"
    child_script = tmp_path / "child.ps1"
    parent_script = tmp_path / "parent.ps1"
    child_script.write_text(
        "Start-Sleep -Seconds 3; "
        f"[System.IO.File]::WriteAllText({powershell_literal(marker)}, 'survived')",
        encoding="utf-8",
    )
    parent_script.write_text(
        "$hostPath = Join-Path $PSHOME 'pwsh.exe'; "
        "if (-not (Test-Path -LiteralPath $hostPath)) { "
        "$hostPath = Join-Path $PSHOME 'powershell.exe' }; "
        "$child = Start-Process -FilePath $hostPath "
        "-ArgumentList @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', "
        f"{powershell_literal(child_script)}) -PassThru; "
        "Wait-Process -Id $child.Id",
        encoding="utf-8",
    )
    command = (
        "$hostPath = Join-Path $PSHOME 'pwsh.exe'; "
        "if (-not (Test-Path -LiteralPath $hostPath)) { "
        "$hostPath = Join-Path $PSHOME 'powershell.exe' }; "
        "$failure = $null; try { Invoke-CheckedProcess -FilePath $hostPath "
        "-ArgumentList @('-NoLogo', '-NoProfile', '-NonInteractive', '-File', "
        f"{powershell_literal(parent_script)}) -TimeoutSeconds 1 | Out-Null; "
        "throw 'timeout was not reported' } catch { $failure = $_ }; "
        "if ($failure.Exception.Message -notmatch 'timed out') { throw $failure }; "
        "Start-Sleep -Seconds 4; "
        f"if (Test-Path -LiteralPath {powershell_literal(marker)}) {{ "
        "throw 'child survived timeout' }; 'process-tree-terminated'"
    )

    result = run_common_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "process-tree-terminated"


def test_write_path_check_rejects_a_reparse_parent_before_any_file_write(
    tmp_path: Path,
) -> None:
    outside = tmp_path / "outside"
    reparse_parent = tmp_path / "reparse-parent"
    command = (
        f"[System.IO.Directory]::CreateDirectory({powershell_literal(outside)}) | Out-Null; "
        "New-Item -ItemType Junction "
        f"-Path {powershell_literal(reparse_parent)} -Target {powershell_literal(outside)} | Out-Null; "
        "$failure = $null; try { Assert-ContainedWritePath "
        f"-Root {powershell_literal(reparse_parent)} "
        f"-Path {powershell_literal(reparse_parent / 'would-escape.txt')} | Out-Null }} "
        "catch { $failure = $_ }; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'reparse') { "
        "throw 'reparse parent was accepted' }; "
        f"if (Test-Path -LiteralPath {powershell_literal(outside / 'would-escape.txt')}) {{ "
        "throw 'write reached the reparse target' }; 'reparse-parent-rejected'"
    )

    result = run_common_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "reparse-parent-rejected"


def test_numba_cache_path_budget_accepts_259_and_rejects_260_characters() -> None:
    accepted_root = "C:\\" + ("a" * 68)
    rejected_root = "C:\\" + ("a" * 69)
    default_root = str(
        Path("C:/Users/PetUser/AppData/Local")
        / "DesktopCompanionDev"
        / "pet-toolchain"
    )
    default_expected_length = len(
        str(
            Path(default_root)
            / "verify"
            / f"verify-{'0' * 32}"
            / "n"
            / "foreground_7ae490adabd67a875187d1bac3e9724aa587038f"
            / "estimate_foreground_ml._resize_nearest_multichannel-5.py312.1.nbc.tmp.0000000000000000"
        )
    )
    assert default_expected_length < 260
    command = (
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(COMMON_SCRIPT)}; "
        f"$accepted = Assert-NumbaCachePathBudget -ToolRoot {powershell_literal(accepted_root)}; "
        "if ($accepted.Length -ne 259) { throw '259-character boundary was not accepted' }; "
        f"$default = Assert-NumbaCachePathBudget -ToolRoot {powershell_literal(default_root)}; "
        f"if ($default.Length -ne {default_expected_length}) {{ throw 'default root did not retain its path margin' }}; "
        "$failure = $null; try { "
        f"Assert-NumbaCachePathBudget -ToolRoot {powershell_literal(rejected_root)} | Out-Null "
        "} catch { $failure = $_ }; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'path budget') { throw '260-character boundary was not rejected' }; "
        "'numba-path-budget-passed'"
    )
    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "numba-path-budget-passed"
    setup_text = SETUP_SCRIPT.read_text(encoding="utf-8")
    verifier_text = VERIFY_SCRIPT.read_text(encoding="utf-8")
    assert "Assert-NumbaCachePathBudget -ToolRoot $canonicalToolRoot" in setup_text
    assert "Assert-NumbaCachePathBudget -ToolRoot $toolRootFull" in verifier_text

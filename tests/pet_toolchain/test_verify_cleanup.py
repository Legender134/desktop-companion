from __future__ import annotations

import os
from pathlib import Path
import stat
import sys

import pytest

from .support import (
    VERIFY_SCRIPT,
    create_windows_junction,
    powershell_literal,
    run_setup_script,
)

def test_verifier_cleanup_stops_on_a_locked_owned_output_without_touching_siblings(
    tmp_path: Path,
) -> None:
    tool_root = tmp_path / "tool-root"
    verify_root = tool_root / "verify"
    workspace = verify_root / "verify-0123456789abcdef0123456789abcdef"
    media_workspace = workspace / "media-0123456789abcdef0123456789abcdef"
    media_workspace.mkdir(parents=True)
    locked_result = media_workspace / "result.json"
    locked_result.write_text("locked", encoding="utf-8")
    sibling = verify_root / "foreign-sibling.txt"
    sibling.write_text("preserve", encoding="utf-8")
    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$verify = {powershell_literal(verify_root)}; "
        f"$workspace = {powershell_literal(workspace)}; "
        f"$media = {powershell_literal(media_workspace)}; "
        f"$locked = {powershell_literal(locked_result)}; "
        "$handle = [System.IO.File]::Open($locked, [System.IO.FileMode]::Open, [System.IO.FileAccess]::Read, [System.IO.FileShare]::None); "
        "try { $failure = $null; try { Remove-VerificationWorkspace -VerifyRoot $verify -Workspace $workspace -MediaWorkspace $media } catch { $failure = $_ }; "
        "if ($null -eq $failure) { throw 'locked cleanup unexpectedly succeeded' }; "
        "if (-not (Test-Path -LiteralPath $workspace)) { throw 'locked cleanup deleted its workspace' }; "
        "'locked-cleanup-blocked' } finally { $handle.Dispose() }"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "locked-cleanup-blocked"
    assert sibling.read_text(encoding="utf-8") == "preserve"


def test_verifier_cleanup_rejects_an_unknown_empty_directory_without_touching_siblings(
    tmp_path: Path,
) -> None:
    tool_root = tmp_path / "tool-root"
    verify_root = tool_root / "verify"
    workspace = verify_root / "verify-0123456789abcdef0123456789abcdef"
    media_workspace = workspace / "media-0123456789abcdef0123456789abcdef"
    unknown_directory = media_workspace / "unexpected-empty-directory"
    unknown_directory.mkdir(parents=True)
    sibling = verify_root / "foreign-sibling.txt"
    sibling.write_text("preserve", encoding="utf-8")
    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$verify = {powershell_literal(verify_root)}; "
        f"$workspace = {powershell_literal(workspace)}; "
        f"$media = {powershell_literal(media_workspace)}; "
        "$failure = $null; try { Remove-VerificationWorkspace -VerifyRoot $verify -Workspace $workspace -MediaWorkspace $media } catch { $failure = $_ }; "
        "if ($null -eq $failure) { throw 'unknown empty directory was removed' }; "
        "if (-not (Test-Path -LiteralPath $workspace)) { throw 'unknown-directory cleanup deleted its workspace' }; "
        "if (-not (Test-Path -LiteralPath (Join-Path $media 'unexpected-empty-directory'))) { throw 'unknown directory was deleted' }; "
        "'unknown-directory-cleanup-blocked'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "unknown-directory-cleanup-blocked"
    assert "PET TOOLCHAIN VERIFIED" not in result.stdout
    assert sibling.read_text(encoding="utf-8") == "preserve"


def test_verifier_cleanup_accepts_only_completed_numba_cache_outputs(
    short_local_tmp_path: Path,
) -> None:
    tool_root = short_local_tmp_path / "tool-root"
    verify_root = tool_root / "verify"
    workspace = verify_root / "verify-0123456789abcdef0123456789abcdef"
    media_workspace = workspace / "media-0123456789abcdef0123456789abcdef"
    numba_module_cache = (
        workspace
        / "n"
        / "alpha_16722395fe3807967f9d89cb1b2b24b5deb292f4"
    )
    numba_module_cache.mkdir(parents=True)
    (numba_module_cache / "estimate_alpha_sm.inner-185.py312.nbi").write_bytes(
        b"numba index"
    )
    (numba_module_cache / "estimate_alpha_sm.inner-185.py312.1.nbc").write_bytes(
        b"numba code"
    )
    sibling = verify_root / "foreign-sibling.txt"
    sibling.write_text("preserve", encoding="utf-8")

    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$verify = {powershell_literal(verify_root)}; "
        f"$workspace = {powershell_literal(workspace)}; "
        f"$media = {powershell_literal(media_workspace)}; "
        "Remove-VerificationWorkspace -VerifyRoot $verify -Workspace $workspace -MediaWorkspace $media; "
        "if (Test-Path -LiteralPath $workspace) { throw 'owned Numba cache workspace survived cleanup' }; "
        "'owned-numba-cache-cleaned'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "owned-numba-cache-cleaned"
    assert sibling.read_text(encoding="utf-8") == "preserve"


def test_verifier_cleanup_rejects_a_numba_cache_junction_and_preserves_its_target(
    short_local_tmp_path: Path,
) -> None:
    tool_root = short_local_tmp_path / "tool-root"
    verify_root = tool_root / "verify"
    workspace = verify_root / "verify-0123456789abcdef0123456789abcdef"
    media_workspace = workspace / "media-0123456789abcdef0123456789abcdef"
    media_workspace.mkdir(parents=True)
    outside_target = short_local_tmp_path / "outside-target"
    outside_target.mkdir()
    outside_sentinel = outside_target / "preserve.txt"
    outside_sentinel.write_text("preserve outside", encoding="utf-8")
    junction = workspace / "n"
    create_windows_junction(junction, outside_target)
    sibling = verify_root / "foreign-sibling.txt"
    sibling.write_text("preserve sibling", encoding="utf-8")

    try:
        result = run_setup_script(
            "$ErrorActionPreference = 'Stop'; "
            f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
            f"$verify = {powershell_literal(verify_root)}; "
            f"$workspace = {powershell_literal(workspace)}; "
            f"$media = {powershell_literal(media_workspace)}; "
            "$failure = $null; try { Remove-VerificationWorkspace -VerifyRoot $verify -Workspace $workspace -MediaWorkspace $media } catch { $failure = $_ }; "
            "if ($null -eq $failure -or $failure.Exception.Message.IndexOf('reparse', [System.StringComparison]::OrdinalIgnoreCase) -lt 0) { throw 'Numba cache junction was not rejected at the reparse gate' }; "
            "if (-not (Test-Path -LiteralPath $workspace)) { throw 'junction rejection removed the workspace' }; "
            "'numba-cache-junction-rejected'"
        )

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "numba-cache-junction-rejected"
        assert outside_sentinel.read_text(encoding="utf-8") == "preserve outside"
        assert sibling.read_text(encoding="utf-8") == "preserve sibling"
    finally:
        if junction.exists():
            os.rmdir(junction)


def test_numba_cleanup_holds_validated_identities_during_a_synchronised_swap(
    short_local_tmp_path: Path,
) -> None:
    workspace = (
        short_local_tmp_path
        / "verify"
        / "verify-0123456789abcdef0123456789abcdef"
    )
    module = workspace / "n" / "alpha_16722395fe3807967f9d89cb1b2b24b5deb292f4"
    owned_name = "estimate_alpha_sm.inner-185.py312.nbi"
    module.mkdir(parents=True)
    (module / owned_name).write_bytes(b"owned cache")
    held = workspace / "held-module"
    outside = short_local_tmp_path / "outside"
    outside.mkdir()
    outside_file = outside / owned_name
    outside_file.write_bytes(b"preserve outside")
    sibling = short_local_tmp_path / "foreign-sibling.txt"
    sibling.write_text("preserve sibling", encoding="utf-8")

    command = (
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$workspace = {powershell_literal(workspace)}; "
        f"$module = {powershell_literal(module)}; "
        f"$held = {powershell_literal(held)}; "
        f"$outside = {powershell_literal(outside)}; "
        "$script:swapAttempted = $false; $script:swapBlocked = $false; $script:swapCompleted = $false; "
        "$plan = New-OwnedNumbaCacheDeletionPlan -WorkspaceRoot $workspace; "
        "$callback = [Action]{ "
        "$script:swapAttempted = $true; "
        "try { "
        "[System.IO.Directory]::Move($module, $held); "
        "$process = Start-Process -FilePath $env:ComSpec -ArgumentList @('/d','/c','mklink','/J',('"' + $module + '"'),('"' + $outside + '"')) -Wait -PassThru -WindowStyle Hidden; "
        "if ($process.ExitCode -ne 0) { throw 'junction creation failed' }; "
        "$script:swapCompleted = $true "
        "} catch { $script:swapBlocked = $true } "
        "}; "
        "try { $plan.Delete($callback); $plan.DeleteWorkspaceIfEmpty() } finally { $plan.Dispose() }; "
        "if (-not $script:swapAttempted) { throw 'synchronised swap was not attempted' }; "
        "if (-not $script:swapBlocked) { throw 'validated module identity was not held against replacement' }; "
        "'identity-bound-numba-cleanup-passed'"
    )
    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "identity-bound-numba-cleanup-passed"
    assert not workspace.exists()
    assert outside_file.read_bytes() == b"preserve outside"
    assert sibling.read_text(encoding="utf-8") == "preserve sibling"


def test_media_cleanup_holds_validated_identities_during_a_synchronised_swap(
    short_local_tmp_path: Path,
) -> None:
    workspace = (
        short_local_tmp_path
        / "verify"
        / "verify-0123456789abcdef0123456789abcdef"
    )
    media = workspace / "media-0123456789abcdef0123456789abcdef"
    media.mkdir(parents=True)
    (media / "source.png").write_bytes(b"owned media")
    held = workspace / "held-media"
    outside = short_local_tmp_path / "outside-media"
    outside.mkdir()
    outside_file = outside / "source.png"
    outside_file.write_bytes(b"preserve outside")
    sibling = short_local_tmp_path / "foreign-sibling.txt"
    sibling.write_text("preserve sibling", encoding="utf-8")

    command = (
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$workspace = {powershell_literal(workspace)}; "
        f"$media = {powershell_literal(media)}; "
        f"$held = {powershell_literal(held)}; "
        f"$outside = {powershell_literal(outside)}; "
        "$script:swapAttempted = $false; $script:swapBlocked = $false; "
        "$plan = New-OwnedVerificationCleanupPlan -WorkspaceRoot $workspace -MediaWorkspace $media; "
        "$callback = [Action]{ "
        "$script:swapAttempted = $true; "
        "try { "
        "[System.IO.Directory]::Move($media, $held); "
        "$process = Start-Process -FilePath $env:ComSpec -ArgumentList @('/d','/c','mklink','/J',('"' + $media + '"'),('"' + $outside + '"')) -Wait -PassThru -WindowStyle Hidden; "
        "if ($process.ExitCode -ne 0) { throw 'junction creation failed' } "
        "} catch { $script:swapBlocked = $true } "
        "}; "
        "try { $plan.Delete($callback); $plan.DeleteWorkspaceIfEmpty() } finally { $plan.Dispose() }; "
        "if (-not $script:swapAttempted) { throw 'synchronised media swap was not attempted' }; "
        "if (-not $script:swapBlocked) { throw 'validated media identity was not held against replacement' }; "
        "'identity-bound-media-cleanup-passed'"
    )
    try:
        result = run_setup_script(command)

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "identity-bound-media-cleanup-passed"
        assert not workspace.exists()
        assert outside_file.read_bytes() == b"preserve outside"
        assert sibling.read_text(encoding="utf-8") == "preserve sibling"
    finally:
        if media.exists() and (
            getattr(os.lstat(media), "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            os.rmdir(media)


def test_media_cleanup_accepts_locked_rife_smoke_artifacts(
    short_local_tmp_path: Path,
) -> None:
    verify_root = short_local_tmp_path / "verify"
    workspace = verify_root / "verify-0123456789abcdef0123456789abcdef"
    media = workspace / "media-0123456789abcdef0123456789abcdef"
    media.mkdir(parents=True)
    for name in ("rife-first.png", "rife-second.png", "rife-mid.png"):
        (media / name).write_bytes(b"owned RIFE smoke artifact")

    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"Remove-VerificationWorkspace -VerifyRoot {powershell_literal(verify_root)} "
        f"-Workspace {powershell_literal(workspace)} -MediaWorkspace {powershell_literal(media)}; "
        "'rife-cleanup-accepted'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "rife-cleanup-accepted"
    assert not workspace.exists()


def test_numba_cleanup_rejects_an_ancestor_swap_before_handle_binding(
    short_local_tmp_path: Path,
) -> None:
    tool_root = short_local_tmp_path / "tool-root"
    verify_root = tool_root / "verify"
    workspace_name = "verify-0123456789abcdef0123456789abcdef"
    workspace = verify_root / workspace_name
    module_name = "alpha_16722395fe3807967f9d89cb1b2b24b5deb292f4"
    owned_name = "estimate_alpha_sm.inner-185.py312.nbi"
    local_file = workspace / "n" / module_name / owned_name
    local_file.parent.mkdir(parents=True)
    local_file.write_bytes(b"local cache")
    held_verify = tool_root / "verify-held"

    outside_verify = short_local_tmp_path / "outside-verify"
    outside_file = outside_verify / workspace_name / "n" / module_name / owned_name
    outside_file.parent.mkdir(parents=True)
    outside_file.write_bytes(b"preserve outside")
    sibling = short_local_tmp_path / "foreign-sibling.txt"
    sibling.write_text("preserve sibling", encoding="utf-8")

    command = (
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$verify = {powershell_literal(verify_root)}; "
        f"$held = {powershell_literal(held_verify)}; "
        f"$outside = {powershell_literal(outside_verify)}; "
        f"$workspace = {powershell_literal(workspace)}; "
        "$script:swapAttempted = $false; "
        "$callback = [Action]{ "
        "$script:swapAttempted = $true; "
        "[System.IO.Directory]::Move($verify, $held); "
        "New-Item -ItemType Junction -Path $verify -Target $outside | Out-Null "
        "}; "
        "$failure = $null; $plan = $null; try { "
        "$plan = New-OwnedNumbaCacheDeletionPlan -WorkspaceRoot $workspace -AfterPathValidationForTest $callback; "
        "$plan.Delete($null); $plan.DeleteWorkspaceIfEmpty() "
        "} catch { $failure = $_ } finally { if ($null -ne $plan) { $plan.Dispose() } }; "
        "if (-not $script:swapAttempted) { throw 'ancestor swap did not run after path validation' }; "
        "if ($null -eq $failure -or $failure.Exception.Message.IndexOf('reparse', [System.StringComparison]::OrdinalIgnoreCase) -lt 0) { throw ('ancestor junction was not rejected by anchored traversal: ' + $failure.Exception.ToString()) }; "
        "'ancestor-swap-rejected'"
    )
    try:
        result = run_setup_script(command)

        assert result.returncode == 0, result.stdout + result.stderr
        assert result.stdout.strip() == "ancestor-swap-rejected"
        assert outside_file.read_bytes() == b"preserve outside"
        assert sibling.read_text(encoding="utf-8") == "preserve sibling"
        assert (held_verify / workspace_name / "n" / module_name / owned_name).read_bytes() == b"local cache"
    finally:
        if verify_root.exists() and (
            getattr(os.lstat(verify_root), "st_file_attributes", 0)
            & stat.FILE_ATTRIBUTE_REPARSE_POINT
        ):
            os.rmdir(verify_root)


def test_malformed_numba_cache_is_rejected_before_media_diagnostics_are_deleted(
    short_local_tmp_path: Path,
) -> None:
    tool_root = short_local_tmp_path / "tool-root"
    verify_root = tool_root / "verify"
    workspace = verify_root / "verify-0123456789abcdef0123456789abcdef"
    media_workspace = workspace / "media-0123456789abcdef0123456789abcdef"
    media_workspace.mkdir(parents=True)
    media_diagnostic = media_workspace / "source.png"
    media_diagnostic.write_bytes(b"preserve media diagnostic")
    malformed_cache = (
        workspace
        / "n"
        / "alpha_16722395fe3807967f9d89cb1b2b24b5deb292f4"
        / "native.dll"
    )
    malformed_cache.parent.mkdir(parents=True)
    malformed_cache.write_bytes(b"reject cache")
    sibling = verify_root / "foreign-sibling.txt"
    sibling.write_text("preserve sibling", encoding="utf-8")

    command = (
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$verify = {powershell_literal(verify_root)}; "
        f"$workspace = {powershell_literal(workspace)}; "
        f"$media = {powershell_literal(media_workspace)}; "
        "$failure = $null; try { Remove-VerificationWorkspace -VerifyRoot $verify -Workspace $workspace -MediaWorkspace $media } catch { $failure = $_ }; "
        "if ($null -eq $failure) { throw 'malformed cache was accepted' }; "
        "'prevalidated-cleanup-passed'"
    )
    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "prevalidated-cleanup-passed"
    assert media_diagnostic.read_bytes() == b"preserve media diagnostic"
    assert malformed_cache.read_bytes() == b"reject cache"
    assert sibling.read_text(encoding="utf-8") == "preserve sibling"


@pytest.mark.parametrize(
    ("relative_path", "contents"),
    [
        (
            "n/alpha_not-a-sha1/estimate_alpha_sm.inner-185.py312.nbi",
            b"bad directory",
        ),
        (
            "n/alpha_16722395fe3807967f9d89cb1b2b24b5deb292f4/nested/cache.nbi",
            b"too deep",
        ),
        (
            "n/alpha_16722395fe3807967f9d89cb1b2b24b5deb292f4/native.dll",
            b"unexpected extension",
        ),
    ],
)
def test_verifier_cleanup_rejects_unowned_numba_cache_shapes(
    short_local_tmp_path: Path, relative_path: str, contents: bytes
) -> None:
    tool_root = short_local_tmp_path / "tool-root"
    verify_root = tool_root / "verify"
    workspace = verify_root / "verify-0123456789abcdef0123456789abcdef"
    media_workspace = workspace / "media-0123456789abcdef0123456789abcdef"
    unexpected = workspace / Path(relative_path)
    unexpected.parent.mkdir(parents=True)
    unexpected.write_bytes(contents)
    sibling = verify_root / "foreign-sibling.txt"
    sibling.write_text("preserve", encoding="utf-8")

    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$verify = {powershell_literal(verify_root)}; "
        f"$workspace = {powershell_literal(workspace)}; "
        f"$media = {powershell_literal(media_workspace)}; "
        "$failure = $null; try { Remove-VerificationWorkspace -VerifyRoot $verify -Workspace $workspace -MediaWorkspace $media } catch { $failure = $_ }; "
        "if ($null -eq $failure) { throw 'unowned Numba cache shape was removed' }; "
        "if (-not (Test-Path -LiteralPath $workspace)) { throw 'failed cleanup removed its workspace' }; "
        "'unowned-numba-cache-rejected'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "unowned-numba-cache-rejected"
    assert unexpected.read_bytes() == contents
    assert sibling.read_text(encoding="utf-8") == "preserve"

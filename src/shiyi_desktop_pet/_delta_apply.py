"""Windows update helpers bundled as Python strings in the frozen executable."""

_SAFE_PATHS = r"""
$ErrorActionPreference = 'Stop'

function Get-Attributes([string]$Path) {
    try {
        $attributes = [IO.File]::GetAttributes($Path)
    } catch [IO.FileNotFoundException], [IO.DirectoryNotFoundException] {
        return $null
    }
    if ($attributes -band [IO.FileAttributes]::ReparsePoint) {
        throw "Update path contains a link: $Path"
    }
    return $attributes
}

function Get-SafeAbsolutePath([string]$Path) {
    if ($Path -notmatch '^[A-Za-z]:\\' -or $Path.Substring(2).Contains(':') -or
        ($Path -split '[\\/]') -contains '..') {
        throw "Invalid absolute update path: $Path"
    }
    $full = [IO.Path]::GetFullPath($Path)
    $cursor = $full
    while ($cursor) {
        $null = Get-Attributes $cursor
        $cursor = [IO.Path]::GetDirectoryName($cursor)
    }
    return $full
}

function Test-ContainsPath([string]$Root, [string]$Path) {
    return ($Root -eq $Path -or $Path.StartsWith($Root.TrimEnd('\') + '\', [StringComparison]::OrdinalIgnoreCase))
}

function Get-UpdatePath([string]$Root, [string]$Relative) {
    if (-not $Relative -or $Relative.Length -gt 1024) { throw 'Invalid relative update path' }
    $parts = $Relative.Split('/')
    $path = $Root
    foreach ($part in $parts) {
        if ($part -match '^unins.*\.(exe|dat|msg)$') { throw 'Protected uninstaller path' }
        if (-not $part -or $part.Length -gt 255 -or $part -match '[\x00-\x1f<>:"\\|?*]|[. ]$' -or
            $part -match '^(CON|PRN|AUX|NUL|CONIN\$|CONOUT\$|(?:COM|LPT)[0-9¹²³])(\.|$)') {
            throw "Invalid relative update path: $Relative"
        }
        $path = [IO.Path]::Combine($path, $part)
        $null = Get-Attributes $path
    }
    return $path
}

function Get-Sha256([string]$Path) {
    $stream = [IO.File]::OpenRead($Path)
    try {
        $algorithm = [Security.Cryptography.SHA256]::Create()
        try { return [BitConverter]::ToString($algorithm.ComputeHash($stream)).Replace('-', '') }
        finally { $algorithm.Dispose() }
    } finally { $stream.Dispose() }
}
"""

APPLY_SCRIPT = r"""
param(
    [Parameter(Mandatory=$true)][string]$PlanDir,
    [Parameter(Mandatory=$true)][int]$CurrentPid,
    [Parameter(Mandatory=$true)][int]$TimeoutSeconds,
    [string]$RelaunchExe
)
""" + _SAFE_PATHS + r"""
function New-TrackedDirectory([string]$Path, [string]$Root) {
    if ($Path -eq $Root) { return }
    $attributes = Get-Attributes $Path
    if ($null -eq $attributes) {
        New-TrackedDirectory ([IO.Path]::GetDirectoryName($Path)) $Root
        $null = [IO.Directory]::CreateDirectory($Path)
        $createdDirs.Add($Path)
    } elseif (-not ($attributes -band [IO.FileAttributes]::Directory)) {
        throw "Update parent path is a file: $Path"
    }
}

function Remove-EmptyParents([string]$Path, [string]$Root) {
    while ($Path -ne $Root) {
        if ($null -eq (Get-Attributes $Path) -or
            -not [IO.Directory]::EnumerateFileSystemEntries($Path).GetEnumerator().MoveNext()) {
            if ([IO.Directory]::Exists($Path)) { [IO.Directory]::Delete($Path) }
            $Path = [IO.Path]::GetDirectoryName($Path)
        } else {
            break
        }
    }
}

function Remove-StageTree([string]$Path) {
    $attributes = Get-Attributes $Path
    if ($null -eq $attributes) { return }
    if ($attributes -band [IO.FileAttributes]::Directory) {
        foreach ($child in [IO.Directory]::GetFileSystemEntries($Path)) { Remove-StageTree $child }
        [IO.Directory]::Delete($Path)
    } else {
        Remove-Item -LiteralPath $Path -Force
    }
}

function Set-InstalledVersion([string]$Root, [string]$Version) {
    $uninstall = 'HKCU:\Software\Microsoft\Windows\CurrentVersion\Uninstall'
    $knownKeys = @('DesktopCompanion_is1', '{024D8DE0-D8D7-46BD-B09D-CB89484282B4}_is1')
    foreach ($key in Get-ChildItem -LiteralPath $uninstall -ErrorAction SilentlyContinue) {
        $location = [string]$key.GetValue('InstallLocation')
        if ($location) {
            try { $location = [IO.Path]::GetFullPath($location).TrimEnd('\') } catch { continue }
            if ($location -ne $Root) { continue }
        } elseif ($key.PSChildName -notin $knownKeys) {
            continue
        }
        Set-ItemProperty -LiteralPath $key.PSPath -Name DisplayVersion -Value $Version
        return
    }
}

$lease = $null
$stage = $null
$ownsStage = $false
$recovery = $false
$mayRestart = $false
$createdDirs = [Collections.Generic.List[string]]::new()
$touched = [Collections.Generic.List[object]]::new()
try {
    $stage = Get-SafeAbsolutePath $PlanDir
    if ([IO.Path]::GetFileName($stage) -notlike 'delta-*') { throw 'Invalid staging directory' }
    $leasePath = Get-UpdatePath $stage '.applying'
    $lease = [IO.File]::Open($leasePath, [IO.FileMode]::Open, [IO.FileAccess]::ReadWrite, [IO.FileShare]::None)
    $ownsStage = $true
    $planPath = Get-UpdatePath $stage 'apply_plan.json'
    $plan = Get-Content -LiteralPath $planPath -Raw -Encoding UTF8 | ConvertFrom-Json
    if (-not $plan.version -or ([string]$plan.version).Length -gt 40) { throw 'Invalid update version' }
    $root = (Get-SafeAbsolutePath $plan.install_dir).TrimEnd('\')
    if ($root.Length -lt 3 -or (Test-ContainsPath $root $stage) -or (Test-ContainsPath $stage $root)) {
        throw 'Invalid installation directory'
    }
    foreach ($base in @($env:APPDATA, $env:LOCALAPPDATA)) {
        if ($base) {
            $data = Join-Path $base 'DesktopCompanion'
            if ((Test-ContainsPath $root $data) -or (Test-ContainsPath $data $root)) {
                throw 'Installation directory overlaps user data'
            }
        }
    }
    if ((Get-UpdatePath $root 'DesktopCompanion.exe') -ne $plan.exe_path -or
        ($RelaunchExe -and $RelaunchExe -ne $plan.exe_path)) {
        throw 'Invalid application executable'
    }
    $backup = Get-UpdatePath $stage 'backup'
    if ($null -ne (Get-Attributes $backup)) { throw 'Backup directory already exists' }
    $running = Get-Process -Id $CurrentPid -ErrorAction SilentlyContinue
    if ($running) {
        try {
            if (-not $running.WaitForExit($TimeoutSeconds * 1000)) { throw 'Application did not exit in time' }
        } finally { $running.Dispose() }
    }
    $mayRestart = $true
    $items = [Collections.Specialized.OrderedDictionary]::new([StringComparer]::OrdinalIgnoreCase)
    $payload = Get-UpdatePath $stage 'payload'
    foreach ($entry in $plan.changed_files) {
        $relative = [string]$entry.path
        $source = Get-UpdatePath $payload $relative
        $item = Get-Item -LiteralPath $source -Force
        if ($item.PSIsContainer -or $item.Length -ne $entry.size -or
            $entry.sha256 -notmatch '^[0-9a-f]{64}$' -or
            (Get-Sha256 $source) -ne $entry.sha256) {
            throw "Staged file failed SHA-256 or size verification: $relative"
        }
        $items.Add($relative, $source)
    }
    foreach ($relative in $plan.deleted_paths) {
        if ($relative -ieq 'DesktopCompanion.exe') { throw 'Cannot delete the application executable' }
        $items.Add($relative, $null)
    }

    # Finish every backup before writing or deleting any installed file.
    $operations = foreach ($relative in $items.Keys) {
        $dest = Get-UpdatePath $root $relative
        $attributes = Get-Attributes $dest
        $saved = $null
        if ($null -ne $attributes) {
            if ($attributes -band [IO.FileAttributes]::Directory) { throw "Expected file at $dest" }
            $saved = Get-UpdatePath $backup $relative
            $null = [IO.Directory]::CreateDirectory([IO.Path]::GetDirectoryName($saved))
            [IO.File]::Copy($dest, $saved, $false)
        }
        [pscustomobject]@{ Destination = $dest; Source = $items[$relative]; Saved = $saved }
    }

    if ($operations) {
        [IO.File]::WriteAllText((Get-UpdatePath $stage '.recovery'), 'Update in progress. Preserve backup if interrupted.')
    }
    foreach ($op in $operations) {
        if ($op.Source) {
            New-TrackedDirectory ([IO.Path]::GetDirectoryName($op.Destination)) $root
            $touched.Add($op)
            [IO.File]::Copy($op.Source, $op.Destination, $true)
        } elseif ($op.Saved) {
            # A failed delete leaves the original file in place.
            [IO.File]::Delete($op.Destination)
            $touched.Add($op)
        }
    }
    Set-InstalledVersion $root $plan.version
    foreach ($op in $operations) {
        if (-not $op.Source) {
            try { Remove-EmptyParents ([IO.Path]::GetDirectoryName($op.Destination)) $root }
            catch { [Console]::Error.WriteLine($_) }
        }
    }
} catch {
    [Console]::Error.WriteLine($_)
    for ($i = $touched.Count - 1; $i -ge 0; $i--) {
        $op = $touched[$i]
        try {
            if ($op.Saved) {
                [IO.File]::Copy($op.Saved, $op.Destination, $true)
            } else {
                [IO.File]::Delete($op.Destination)
            }
        } catch {
            $recovery = $true
            [Console]::Error.WriteLine($_)
        }
    }
    for ($i = $createdDirs.Count - 1; $i -ge 0; $i--) {
        try { Remove-EmptyParents $createdDirs[$i] $root }
        catch { [Console]::Error.WriteLine($_) }
    }
} finally {
    if ($lease) { $lease.Dispose() }
    try {
        if ($ownsStage) {
            if ($recovery) {
                [IO.File]::WriteAllText((Join-Path $stage '.recovery'), 'Rollback incomplete. Preserve backup.')
            } else {
                Remove-StageTree $stage
            }
        }
    } finally {
        Remove-Item -LiteralPath $PSCommandPath -Force
    }
}
if ($mayRestart -and $RelaunchExe -and -not $recovery) {
    $exe = Get-SafeAbsolutePath $RelaunchExe
    Start-Process -FilePath $exe -WorkingDirectory ([IO.Path]::GetDirectoryName($exe))
}
"""

INSTALLER_SCRIPT = r"""
param([Parameter(Mandatory=$true)][string]$Installer, [Parameter(Mandatory=$true)][string]$Sha256)
""" + _SAFE_PATHS + r"""
$path = $null
try {
    $path = Get-SafeAbsolutePath $Installer
    if ([IO.Path]::GetExtension($path) -ne '.exe' -or $Sha256 -notmatch '^[0-9a-f]{64}$') {
        throw 'Invalid installer'
    }
    if ((Get-Sha256 $path) -ne $Sha256) {
        throw 'Installer failed SHA-256 verification'
    }
    $setup = Start-Process -FilePath $path -WorkingDirectory ([IO.Path]::GetDirectoryName($path)) -PassThru
    try { $setup.WaitForExit() } finally { $setup.Dispose() }
} finally {
    try {
        if ($path) {
            for ($i = 0; $i -lt 60; $i++) {
                try {
                    if ($null -ne (Get-Attributes $path)) { Remove-Item -LiteralPath $path -Force }
                    break
                } catch [System.IO.IOException], [System.UnauthorizedAccessException] {
                    Start-Sleep -Seconds 1
                }
            }
        }
    } finally {
        Remove-Item -LiteralPath $PSCommandPath -Force
    }
}
"""

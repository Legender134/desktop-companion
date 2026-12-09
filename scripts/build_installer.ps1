$ErrorActionPreference = 'Stop'

$scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = [System.IO.Path]::GetFullPath((Join-Path $scriptRoot '..'))
$buildApp = Join-Path $scriptRoot 'build_app.ps1'
$installerScript = Join-Path $repoRoot 'packaging\installer.iss'
$languageFile = Join-Path $repoRoot 'packaging\languages\ChineseSimplified.isl'
$artifactsDir = Join-Path $repoRoot 'artifacts'
$expectedLanguageHash = '869E43E7C7B8D20C7E4397C8E98F7D1B7CF0528803ACDF019AD350143EC85469'

$appVersion = [regex]::Match([System.IO.File]::ReadAllText($installerScript), '(?m)^AppVersion=(\d+(?:\.\d+){1,3})\r?$')
if (-not $appVersion.Success) {
    throw "Missing numeric AppVersion in $installerScript"
}
$installerBaseName = "DesktopCompanion-$($appVersion.Groups[1].Value)-setup"
$expectedInstaller = Join-Path $artifactsDir "$installerBaseName.exe"

function Get-InnoInstallRecords {
    $records = [System.Collections.Generic.List[object]]::new()
    $seen = [System.Collections.Generic.HashSet[string]]::new([System.StringComparer]::OrdinalIgnoreCase)
    $subKeyPrefix = 'Software\Microsoft\Windows\CurrentVersion\Uninstall'
    $hives = @(
        [pscustomobject]@{ Name = 'HKEY_CURRENT_USER'; Value = [Microsoft.Win32.RegistryHive]::CurrentUser },
        [pscustomobject]@{ Name = 'HKEY_LOCAL_MACHINE'; Value = [Microsoft.Win32.RegistryHive]::LocalMachine }
    )
    foreach ($hive in $hives) {
        foreach ($view in @([Microsoft.Win32.RegistryView]::Registry64, [Microsoft.Win32.RegistryView]::Registry32)) {
            $base = [Microsoft.Win32.RegistryKey]::OpenBaseKey($hive.Value, $view)
            try {
                foreach ($keyName in @('Inno Setup 7_is1', 'Inno Setup 6_is1')) {
                    $subKey = "$subKeyPrefix\$keyName"
                    $key = $base.OpenSubKey($subKey, $false)
                    if ($null -eq $key) {
                        continue
                    }
                    try {
                        $installLocationText = [string]$key.GetValue(
                            'InstallLocation',
                            $null,
                            [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames
                        )
                        $displayVersionText = [string]$key.GetValue(
                            'DisplayVersion',
                            $null,
                            [Microsoft.Win32.RegistryValueOptions]::DoNotExpandEnvironmentNames
                        )
                    }
                    finally {
                        $key.Dispose()
                    }
                    if (-not $installLocationText -or -not $displayVersionText) {
                        continue
                    }
                    $installLocation = [System.IO.Path]::GetFullPath($installLocationText).TrimEnd('\', '/')
                    $displayVersion = [version]$displayVersionText
                    $canonicalIdentity = "$installLocation|$displayVersion"
                    if ($seen.Add($canonicalIdentity)) {
                        $records.Add([pscustomobject]@{
                            RegistryPath = "$($hive.Name)[$view]\$subKey"
                            InstallLocation = $installLocation
                            DisplayVersion = $displayVersion
                        })
                    }
                }
            }
            finally {
                $base.Dispose()
            }
        }
    }
    return $records.ToArray()
}

function Assert-OfficialInnoSignature {
    param([Parameter(Mandatory = $true)][string]$Path)

    $signature = Get-AuthenticodeSignature -FilePath $Path
    if ($signature.Status -ne [System.Management.Automation.SignatureStatus]::Valid) {
        throw "Inno file does not have a valid Authenticode signature: $Path ($($signature.Status))"
    }
    $subject = $signature.SignerCertificate.Subject
    if ($subject -notmatch '(^|,\s*)O=Pyrsys B\.V\.(,|$)') {
        throw "Unexpected Inno Authenticode publisher for $Path`: $subject"
    }
    return $signature
}

function Get-InnoCompilerEvidence {
    param(
        [Parameter(Mandatory = $true)][string]$Compiler,
        [Parameter(Mandatory = $true)][object[]]$InstallRecords
    )

    $compilerPath = (Resolve-Path -LiteralPath $Compiler).Path
    $compilerDirectory = [System.IO.Path]::GetFullPath((Split-Path -Parent $compilerPath)).TrimEnd('\', '/')
    $compilerSignature = Assert-OfficialInnoSignature -Path $compilerPath

    $banner = (& $compilerPath /? 2>&1 | Out-String)
    $bannerExitCode = $LASTEXITCODE
    if ($bannerExitCode -notin @(0, 1) -or $banner -notmatch 'Inno Setup [67] Command-Line Compiler' -or $banner -notmatch 'https://www\.innosetup\.com') {
        throw "Selected compiler did not produce the official Inno banner: $compilerPath"
    }

    $adjacentUninstaller = Join-Path $compilerDirectory 'unins000.exe'
    if (-not (Test-Path -LiteralPath $adjacentUninstaller -PathType Leaf)) {
        throw "Selected compiler has no adjacent signed version evidence: $compilerPath"
    }
    $uninstallerSignature = Assert-OfficialInnoSignature -Path $adjacentUninstaller
    if ($uninstallerSignature.SignerCertificate.Subject -cne $compilerSignature.SignerCertificate.Subject) {
        throw "Compiler and adjacent uninstaller publishers differ: $compilerPath"
    }
    $versionText = (Get-Item -LiteralPath $adjacentUninstaller).VersionInfo.ProductVersion
    $versionMatch = [regex]::Match($versionText, '\d+(?:\.\d+){1,3}')
    if (-not $versionMatch.Success) {
        throw "Adjacent signed file has no version evidence: $adjacentUninstaller"
    }
    $version = [version]$versionMatch.Value

    $matchingRecords = @($InstallRecords | Where-Object {
        $_.InstallLocation.Equals($compilerDirectory, [System.StringComparison]::OrdinalIgnoreCase)
    })
    if ($matchingRecords.Count -ne 1) {
        throw "Expected exactly one uninstall record bound to selected compiler directory, found $($matchingRecords.Count): $compilerDirectory"
    }
    if ($matchingRecords[0].DisplayVersion -ne $version) {
        throw "Registry/file version evidence differs for $compilerPath`: registry=$($matchingRecords[0].DisplayVersion), file=$version"
    }

    return [pscustomobject]@{
        Compiler = $compilerPath
        Version = $version
        Publisher = $compilerSignature.SignerCertificate.Subject
        RegistryPath = $matchingRecords[0].RegistryPath
    }
}

function Find-InnoCompiler {
    $records = @(Get-InnoInstallRecords)
    $candidates = @(
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 7\ISCC.exe'),
        (Join-Path $env:LOCALAPPDATA 'Programs\Inno Setup 6\ISCC.exe'),
        (Join-Path $env:ProgramFiles 'Inno Setup 7\ISCC.exe'),
        (Join-Path $env:ProgramFiles 'Inno Setup 6\ISCC.exe')
    )
    if (${env:ProgramFiles(x86)}) {
        $candidates += @(
            (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 7\ISCC.exe'),
            (Join-Path ${env:ProgramFiles(x86)} 'Inno Setup 6\ISCC.exe')
        )
    }
    $candidates += @($records | ForEach-Object { Join-Path $_.InstallLocation 'ISCC.exe' })
    $trustedCandidates = @(
        $candidates |
            Where-Object { $_ -and (Test-Path -LiteralPath $_ -PathType Leaf) } |
            ForEach-Object { (Resolve-Path -LiteralPath $_).Path } |
            Select-Object -Unique
    )

    $pathCommand = Get-Command ISCC.exe -ErrorAction SilentlyContinue | Select-Object -First 1
    if ($null -ne $pathCommand) {
        $pathCompiler = (Resolve-Path -LiteralPath $pathCommand.Source).Path
        if ($pathCompiler -notin $trustedCandidates) {
            throw "Refusing unbound ISCC.exe from PATH: $pathCompiler"
        }
    }
    if ($trustedCandidates.Count -ne 1) {
        throw "Expected exactly one trusted Inno compiler, found $($trustedCandidates.Count): $($trustedCandidates -join ', ')"
    }
    return Get-InnoCompilerEvidence -Compiler $trustedCandidates[0] -InstallRecords $records
}

if (-not (Test-Path -LiteralPath $languageFile -PathType Leaf)) {
    throw "Missing Simplified Chinese Inno Setup messages file: $languageFile"
}
$languageText = [System.IO.File]::ReadAllText($languageFile).Replace("`r`n", "`n")
$languageBytes = [System.Text.Encoding]::UTF8.GetBytes($languageText)
$sha256 = [System.Security.Cryptography.SHA256]::Create()
try {
    # Git may check text out as LF or CRLF. Verify the pinned translation's
    # normalized content so a standard Windows autocrlf checkout still builds.
    $languageHash = [System.Convert]::ToHexString($sha256.ComputeHash($languageBytes))
}
finally {
    $sha256.Dispose()
}
if ($languageHash -ne $expectedLanguageHash) {
    throw "Unexpected Simplified Chinese messages hash: $languageHash"
}

$inno = Find-InnoCompiler
$iscc = $inno.Compiler
$version = $inno.Version
if ($version -lt [version]'6.7.3' -or $version -ge [version]'8.0') {
    throw "Unsupported Inno Setup version $version; expected >=6.7.3,<8"
}
Write-Output "Inno Setup compiler: $iscc ($version); publisher=$($inno.Publisher); registry=$($inno.RegistryPath)"
Write-Output "Simplified Chinese messages: $languageFile ($languageHash)"

Push-Location $repoRoot
try {
    & $buildApp
    if ($LASTEXITCODE -ne 0) {
        throw 'Application build failed'
    }

    if (-not (Test-Path -LiteralPath $artifactsDir -PathType Container)) {
        [void][System.IO.Directory]::CreateDirectory($artifactsDir)
    }
    $stagingPath = Join-Path $artifactsDir ".staging-installer-$([guid]::NewGuid().ToString('N'))"
    $stagingDir = (New-Item -ItemType Directory -Path $stagingPath).FullName
    try {
        & $iscc "/O$stagingDir" "/F$installerBaseName" $installerScript
        if ($LASTEXITCODE -ne 0) {
            throw "Inno Setup compilation failed with exit code $LASTEXITCODE"
        }

        $stagedInstaller = Join-Path $stagingDir "$installerBaseName.exe"
        $installers = @(Get-ChildItem -LiteralPath $stagingDir -File -Filter '*.exe')
        if ($installers.Count -ne 1 -or $installers[0].FullName -ne $stagedInstaller) {
            throw "Expected one fresh installer at $stagedInstaller"
        }

        $reader = [System.IO.BinaryReader]::new([System.IO.File]::OpenRead($stagedInstaller))
        try {
            $size = $reader.BaseStream.Length
            if ($size -lt 64 -or $reader.ReadUInt16() -ne 0x5A4D) {
                throw "Invalid DOS header in $stagedInstaller"
            }
            $reader.BaseStream.Position = 60
            $peOffset = $reader.ReadInt32()
            if ($peOffset -lt 64 -or $peOffset -gt ($size - 24)) {
                throw "Invalid PE header offset in $stagedInstaller"
            }
            $reader.BaseStream.Position = $peOffset
            if ($reader.ReadUInt32() -ne 0x4550) {
                throw "Invalid PE signature in $stagedInstaller"
            }
        }
        finally {
            $reader.Dispose()
        }

        $hash = (Get-FileHash -LiteralPath $stagedInstaller -Algorithm SHA256).Hash
        # Both paths are on the same volume, so the overwrite is a single rename.
        [System.IO.File]::Move($stagedInstaller, $expectedInstaller, $true)
        Write-Output "Installer: $expectedInstaller"
        Write-Output "SHA256: $hash"
        Write-Output "Size: $size bytes"
    }
    finally {
        if ((Split-Path -Parent $stagingDir) -eq $artifactsDir) {
            Remove-Item -LiteralPath $stagingDir -Recurse -Force -ErrorAction Continue
        }
    }
}
finally {
    Pop-Location
}

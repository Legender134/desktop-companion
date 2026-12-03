$ErrorActionPreference = 'Stop'

$scriptRoot = Split-Path -Parent $MyInvocation.MyCommand.Path
$repoRoot = (Resolve-Path (Join-Path $scriptRoot '..')).Path
$python = Join-Path $repoRoot '.venv\Scripts\python.exe'
$spec = Join-Path $repoRoot 'packaging\DesktopCompanion.spec'
$exe = Join-Path $repoRoot 'dist\DesktopCompanion\DesktopCompanion.exe'

if (-not (Test-Path -LiteralPath $python -PathType Leaf)) {
    throw "Missing build interpreter: $python"
}

Push-Location $repoRoot
try {
    & $python -m pytest -q --ignore=tests/integration/test_frozen_smoke.py
    if ($LASTEXITCODE -ne 0) {
        throw 'Source test suite failed'
    }

    & $python -m PyInstaller --noconfirm --clean $spec
    if ($LASTEXITCODE -ne 0) {
        throw 'PyInstaller build failed'
    }

    if (-not (Test-Path -LiteralPath $exe -PathType Leaf)) {
        throw "PyInstaller did not produce the expected executable: $exe"
    }

    # Run the same four-pet release contract against the new windowed executable.
    & $python -m pytest -q -s tests/integration/test_frozen_smoke.py
    if ($LASTEXITCODE -ne 0) {
        throw 'Frozen self-test failed'
    }
}
finally {
    Pop-Location
}

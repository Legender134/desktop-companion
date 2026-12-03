from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from .support import (
    LOCK_PATH,
    MEDIA_LOCK,
    REPO_ROOT,
    VERIFY_SCRIPT,
    powershell,
    powershell_literal,
    run_common_script,
    run_setup_script,
)

def test_verifier_is_read_only_by_contract() -> None:
    source = VERIFY_SCRIPT.read_text(encoding="utf-8").casefold()
    forbidden = (
        "invoke-webrequest",
        "pip install",
        "new-itemproperty",
        "set-itemproperty",
        "setenvironmentvariable",
        "current.json.tmp",
    )

    assert all(token not in source for token in forbidden)
    assert "pet toolchain verified" in source


def test_verifier_wires_locked_rife_into_inventory_interface_and_media_gates() -> None:
    source = VERIFY_SCRIPT.read_text(encoding="utf-8")

    assert "rife = Resolve-ManifestEntrypoint" in source
    assert "foreach ($toolName in @('ffmpeg', 'imagemagick', 'libwebp', 'rife'))" in source
    assert "Assert-RifeInterface -Path $toolPaths.rife" in source
    assert "-RifeModelPath $rifeModelPath" in source


def test_verifier_accepts_rife_in_the_installed_manifest(tmp_path: Path) -> None:
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    digest = "a" * 64
    candidate = tmp_path / "candidate"
    candidate.mkdir()
    installed = {
        "lockDigest": digest,
        "assets": {
            "extractor": {
                "sha256": lock["extractor"]["sha256"],
                "size": lock["extractor"]["size"],
            },
            "tools": {
                name: {"sha256": item["sha256"], "size": item["size"]}
                for name, item in lock["tools"].items()
            },
            "models": {
                name: {"sha256": item["sha256"], "size": item["size"]}
                for name, item in lock["models"].items()
            },
        },
        "python": {
            "interpreter": "python/Scripts/python.exe",
            "freeze": ["example==1"],
            "fileCount": 1,
            "treeSha256": "b" * 64,
            "runtimeVersion": "Python 3.12.10",
            "runtimePublisher": "CN=Python Software Foundation",
        },
        "entrypoints": {
            "tools": {
                name: f"tools/{name}/{item['entrypoint']}"
                for name, item in lock["tools"].items()
            },
            "models": {
                name: item["entrypoint"] for name, item in lock["models"].items()
            },
        },
    }
    (candidate / "installed.json").write_text(
        json.dumps(installed), encoding="utf-8"
    )
    result = run_common_script(
        f". {powershell_literal(VERIFY_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$lock = Read-PetToolchainLock -LockPath {powershell_literal(LOCK_PATH)}; "
        "$installed = Read-InstalledManifest "
        f"-CandidateRoot {powershell_literal(candidate)} -Lock $lock -LockDigest '{digest}'; "
        "$installed.entrypoints.tools.rife"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "tools/rife/rife-ncnn-vulkan.exe"


def test_verifier_accepts_a_real_rife_interpolation_result(tmp_path: Path) -> None:
    workspace = tmp_path / "media"
    workspace.mkdir()
    for name in (
        "cutout-isnet-anime.png",
        "cutout-u2net_human_seg.png",
        "cutout-isnet-anime.webp",
        "rife-mid.png",
    ):
        (workspace / name).write_bytes(b"locked-output")
    result_path = tmp_path / "media-result.json"
    result_path.write_text(
        json.dumps(
            {
                "schemaVersion": 1,
                "tools": {
                    "ffmpeg": "ffmpeg version 9.0.1",
                    "ffprobe": "ffprobe version 9.0.1",
                    "magick": "Version: ImageMagick 7.1.2-29 Q16 x64",
                    "cwebp": "1.6.0",
                },
                "source": {
                    "width": 256,
                    "height": 256,
                    "opencvBounds": [0, 0, 256, 256],
                },
                "models": {
                    model_name: {
                        "relativePath": f"cutout-{model_name}.png",
                        "alpha": {
                            "minimum": 0,
                            "maximum": 255,
                            "transparentPixels": 32768,
                            "opaquePixels": 32768,
                        },
                    }
                    for model_name in ("isnet-anime", "u2net_human_seg")
                },
                "webp": {
                    "relativePath": "cutout-isnet-anime.webp",
                    "width": 256,
                    "height": 256,
                    "hasAlpha": True,
                    "alphaMin": 0,
                    "alphaMax": 255,
                },
                "preview": {"frames": 4, "durationSeconds": 0.4},
                "interpolation": {
                    "relativePath": "rife-mid.png",
                    "width": 64,
                    "height": 64,
                    "distinctFromInputs": True,
                },
            }
        ),
        encoding="utf-8",
    )
    result = run_common_script(
        f". {powershell_literal(VERIFY_SCRIPT)} "
        f"-QtPython {powershell_literal(Path(sys.executable))}; "
        f"$payload = Get-Content -LiteralPath {powershell_literal(result_path)} -Raw | ConvertFrom-Json; "
        "$path = Assert-MediaResult -Result $payload "
        f"-Workspace {powershell_literal(workspace)}; "
        "$path"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip().casefold() == str(
        workspace / "cutout-isnet-anime.webp"
    ).casefold()


def test_verifier_starts_python_stages_isolated_with_clean_environments(
    tmp_path: Path,
) -> None:
    attacker_site = tmp_path / "attacker-site"
    attacker_site.mkdir()
    attacker_marker = tmp_path / "sitecustomize-ran.txt"
    outside_cache = tmp_path / "outside-numba-cache"
    media_workspace = tmp_path / "verify" / "media-0123456789abcdef0123456789abcdef"
    media_workspace.mkdir(parents=True)
    result_json = media_workspace / "result.json"
    probe_script = tmp_path / "media-probe.py"
    (attacker_site / "sitecustomize.py").write_text(
        "import os\n"
        "from pathlib import Path\n"
        "Path(os.environ['PET_MARKER']).write_text('startup injection ran')\n"
        "Path(os.environ['NUMBA_CACHE_DIR']).mkdir(parents=True, exist_ok=True)\n",
        encoding="utf-8",
    )
    probe_script.write_text(
        "import json, os, sys\n"
        "print(json.dumps({\n"
        "    'numba_cache': os.environ.get('NUMBA_CACHE_DIR'),\n"
        "    'pythonpath': os.environ.get('PYTHONPATH'),\n"
        "    'isolated': sys.flags.isolated,\n"
        "    'dont_write_bytecode': sys.dont_write_bytecode,\n"
        "    'argv': sys.argv[1:],\n"
        "}))\n",
        encoding="utf-8",
    )
    expected_cache = media_workspace.parent / "n"

    command = (
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$env:PYTHONPATH = {powershell_literal(attacker_site)}; "
        f"$env:PET_MARKER = {powershell_literal(attacker_marker)}; "
        f"$env:NUMBA_CACHE_DIR = {powershell_literal(outside_cache)}; "
        "$tools = [ordered]@{ ffmpeg = 'C:\\locked\\ffmpeg.exe'; imagemagick = 'C:\\locked\\magick.exe'; libwebp = 'C:\\locked\\cwebp.exe'; rife = 'C:\\locked\\rife.exe' }; "
        "$details = Invoke-MediaVerificationProcess "
        f"-PythonPath {powershell_literal(Path(sys.executable))} "
        f"-MediaScript {powershell_literal(probe_script)} "
        "-ModelsRoot 'C:\\locked\\models' -ToolPaths $tools -FfprobePath 'C:\\locked\\ffprobe.exe' "
        "-RifeModelPath 'C:\\locked\\rife-anime' "
        f"-WorkspaceRoot {powershell_literal(media_workspace.parent)} -WorkDir {powershell_literal(media_workspace)} -ResultJson {powershell_literal(result_json)}; "
        "$state = $details.StdOut | ConvertFrom-Json; "
        f"if ($state.numba_cache -cne {powershell_literal(expected_cache)}) {{ throw 'private Numba cache was not injected before startup' }}; "
        "if ($null -ne $state.pythonpath) { throw 'media Python inherited PYTHONPATH' }; "
        "if ([int]$state.isolated -ne 1 -or -not [bool]$state.dont_write_bytecode) { throw 'media Python flags were not isolated and bytecode-free' }; "
        "$cacheArgument = [array]::IndexOf([string[]]$state.argv, '--numba-cache-dir'); "
        f"if ($cacheArgument -lt 0 -or $state.argv[$cacheArgument + 1] -cne {powershell_literal(expected_cache)}) {{ throw 'media Python omitted the explicit sibling cache argument' }}; "
        "$rifeArgument = [array]::IndexOf([string[]]$state.argv, '--rife'); "
        "if ($rifeArgument -lt 0 -or $state.argv[$rifeArgument + 1] -cne 'C:\\locked\\rife.exe') { throw 'media Python omitted the locked RIFE executable' }; "
        "$rifeModelArgument = [array]::IndexOf([string[]]$state.argv, '--rife-model'); "
        "if ($rifeModelArgument -lt 0 -or $state.argv[$rifeModelArgument + 1] -cne 'C:\\locked\\rife-anime') { throw 'media Python omitted the locked RIFE anime model' }; "
        "'isolated-media-python-passed'"
    )
    result = run_setup_script(command)

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "isolated-media-python-passed"
    assert not attacker_marker.exists()
    assert not outside_cache.exists()

    flag_code = (
        "import json, sys; "
        "print(json.dumps({'ignore_environment': sys.flags.ignore_environment, "
        "'dont_write_bytecode': sys.dont_write_bytecode}))"
    )
    flag_probe = run_common_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        "$details = Invoke-CheckedProcess "
        f"-FilePath {powershell_literal(Path(sys.executable))} "
        f"-ArgumentList @('-I', '-B', '-c', {powershell_literal(flag_code)}) "
        "-TimeoutSeconds 60 -Environment @{ PYTHONDONTWRITEBYTECODE = '1' } -CleanEnvironment; "
        "$details.StdOut",
        environment={
            "PYTHONPATH": str(attacker_site),
            "PYTHONDONTWRITEBYTECODE": "0",
        },
    )

    assert flag_probe.returncode == 0, flag_probe.stdout + flag_probe.stderr
    assert json.loads(flag_probe.stdout) == {
        "ignore_environment": 1,
        "dont_write_bytecode": True,
    }

    freeze_probe = run_common_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$expectedPython = {powershell_literal(Path(sys.executable))}; "
        f"$expectedQtScript = {powershell_literal(tmp_path / 'verify-qt.py')}; "
        f"$expectedWebp = {powershell_literal(tmp_path / 'preview.webp')}; "
        "$script:freezeSeen = $false; "
        "$script:qtSeen = $false; "
        "function Invoke-CheckedProcess { "
        "param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [hashtable]$Environment = @{}, [switch]$CleanEnvironment); "
        "if ($FilePath -cne $expectedPython -or -not [System.IO.Path]::IsPathRooted($FilePath)) { throw 'verifier did not use the absolute supplied Python' }; "
        "if (-not $CleanEnvironment) { throw 'verifier Python stage was not clean' }; "
        "if ($ArgumentList -contains 'freeze') { "
        "$expectedArguments = @('-I', '-B', '-m', 'pip', '--isolated', 'freeze', '--all'); "
        "if (($ArgumentList -join [char]0) -cne ($expectedArguments -join [char]0)) { throw 'candidate freeze was not Python/pip isolated and bytecode-free' }; "
        "if ($TimeoutSeconds -ne 120) { throw 'candidate freeze timeout changed' }; "
        "if ($Environment.PYTHONDONTWRITEBYTECODE -cne '1' -or $Environment.Count -ne 1) { throw 'candidate freeze safe environment changed' }; "
        "$script:freezeSeen = $true; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = 'example==1'; StdErr = '' } }; "
        "if ($ArgumentList -contains $expectedQtScript) { "
        "$expectedArguments = @('-I', '-B', $expectedQtScript, $expectedWebp); "
        "if (($ArgumentList -join [char]0) -cne ($expectedArguments -join [char]0)) { throw 'Qt Python was not isolated and bytecode-free' }; "
        "if ($TimeoutSeconds -ne 60 -or $Environment.Count -ne 1 -or $Environment.PATH -cne '') { throw 'Qt Python process contract changed' }; "
        "$script:qtSeen = $true; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = '{\"ok\":true}'; StdErr = '' } }; "
        "$expectedArguments = @('-I', '-B', '--version'); "
        "if (($ArgumentList -join [char]0) -cne ($expectedArguments -join [char]0)) { throw 'candidate version probe was not Python isolated and bytecode-free' }; "
        "if ($TimeoutSeconds -ne 60 -or $Environment.PYTHONDONTWRITEBYTECODE -cne '1' -or $Environment.Count -ne 1) { throw 'candidate version process contract changed' }; "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = 'Python 3.12.10'; StdErr = '' } "
        "}; "
        "Assert-PythonEnvironment -PythonPath $expectedPython -ExpectedFreeze @('example==1') "
        "-RuntimeVersion 'Python 3.12.10' -VersionRegex '^Python 3\\.12\\.\\d+$'; "
        "if (-not $script:freezeSeen) { throw 'candidate freeze probe was skipped' }; "
        "$qt = Invoke-QtVerificationProcess -PythonPath $expectedPython -QtScript $expectedQtScript -WebpPath $expectedWebp; "
        "if (-not $script:qtSeen -or $qt.StdOut -cne '{\"ok\":true}') { throw 'Qt Python result contract changed' }; "
        "'isolated-verifier-python-stages-passed'",
        environment={
            "PYTHONPATH": str(attacker_site),
            "PIP_TARGET": str(tmp_path / "outside-pip-target"),
            "PIP_CONFIG_FILE": str(tmp_path / "attacker-pip.ini"),
        },
    )

    assert freeze_probe.returncode == 0, freeze_probe.stdout + freeze_probe.stderr
    assert freeze_probe.stdout.strip() == "isolated-verifier-python-stages-passed"


def run_installed_toolchain_verifier(
    *, tool_root: Path, candidate_root: Path
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [
            powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(VERIFY_SCRIPT),
            "-ToolRoot",
            str(tool_root),
            "-CandidateRoot",
            str(candidate_root),
            "-NoCurrentPointer",
            "-QtPython",
            str(sys.executable),
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )


def test_verifier_rejects_an_outside_candidate_without_reading_current(
    tmp_path: Path,
) -> None:
    tool_root = tmp_path / "tool-root"
    outside_candidate = tmp_path / "outside-candidate"
    tool_root.mkdir()
    outside_candidate.mkdir()
    current_path = tool_root / "current.json"
    original_pointer = b"not-json-and-not-to-be-read"
    current_path.write_bytes(original_pointer)

    completed = run_installed_toolchain_verifier(
        tool_root=tool_root, candidate_root=outside_candidate
    )

    assert completed.returncode != 0
    assert "candidate" in (completed.stdout + completed.stderr).casefold()
    assert current_path.read_bytes() == original_pointer
    assert sorted(path.name for path in tool_root.iterdir()) == ["current.json"]


def verifier_manifest(lock_digest: str) -> dict[str, object]:
    lock = json.loads(LOCK_PATH.read_text(encoding="utf-8"))
    return {
        "lockDigest": lock_digest,
        "assets": {
            "extractor": {
                "sha256": lock["extractor"]["sha256"],
                "size": lock["extractor"]["size"],
            },
            "tools": {
                tool_name: {
                    "sha256": lock["tools"][tool_name]["sha256"],
                    "size": lock["tools"][tool_name]["size"],
                }
                for tool_name in ("ffmpeg", "imagemagick", "libwebp", "rife")
            },
            "models": {
                model_name: {
                    "sha256": lock["models"][model_name]["sha256"],
                    "size": lock["models"][model_name]["size"],
                }
                for model_name in ("isnet-anime", "u2net_human_seg")
            },
        },
        "python": {
            "interpreter": "python/Scripts/python.exe",
            "freeze": [],
            "fileCount": 1,
            "treeSha256": "0" * 64,
            "runtimeVersion": "Python 3.12.10",
            "runtimePublisher": "CN=Python Software Foundation, O=Python Software Foundation, L=Beaverton, S=Oregon, C=US",
        },
        "entrypoints": {
            "tools": {
                "ffmpeg": "tools/ffmpeg/bin/ffmpeg.exe",
                "imagemagick": "tools/imagemagick/magick.exe",
                "libwebp": "tools/libwebp/bin/cwebp.exe",
                "rife": "tools/rife/rife-ncnn-vulkan.exe",
            },
            "models": {
                model_name: lock["models"][model_name]["entrypoint"]
                for model_name in ("isnet-anime", "u2net_human_seg")
            },
        },
    }


def test_verifier_rejects_absolute_manifest_entrypoints_without_workspace_write(
    tmp_path: Path,
) -> None:
    tool_root = tmp_path / "tool-root"
    candidate_root = tool_root / "staging-candidate"
    candidate_root.mkdir(parents=True)
    lock_digest = hashlib.sha256(LOCK_PATH.read_bytes() + MEDIA_LOCK.read_bytes()).hexdigest()
    manifest = verifier_manifest(lock_digest)
    manifest["entrypoints"]["tools"]["ffmpeg"] = str(tmp_path / "outside.exe")
    installed_path = candidate_root / "installed.json"
    installed_path.write_text(json.dumps(manifest), encoding="utf-8")
    before_paths = sorted(
        path.relative_to(tool_root).as_posix() for path in tool_root.rglob("*")
    )
    before_bytes = installed_path.read_bytes()

    completed = run_installed_toolchain_verifier(
        tool_root=tool_root, candidate_root=candidate_root
    )

    assert completed.returncode != 0
    assert "path escapes tool root" in (completed.stdout + completed.stderr).casefold()
    assert installed_path.read_bytes() == before_bytes
    assert sorted(
        path.relative_to(tool_root).as_posix() for path in tool_root.rglob("*")
    ) == before_paths


@pytest.mark.parametrize(
    "payload",
    (
        "\ufeff{\"ok\":true}",
        "{\"ok\":true} trailing-log",
        "{\"ok\":true,\"ok\":false}",
        "{/*comment*/\"ok\":true}",
        "{\"ok\":NaN}",
        "{\"ok\":Infinity}",
    ),
)
def test_verifier_rejects_noncanonical_single_json_object(payload: str) -> None:
    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$payload = {powershell_literal(payload)}; "
        "$failure = $null; try { ConvertFrom-ExactlyOneJsonObject -StdOut $payload -Context 'test JSON' } catch { $failure = $_ }; "
        "if ($null -eq $failure) { throw 'noncanonical JSON was accepted' }; "
        "'noncanonical-json-rejected'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "noncanonical-json-rejected"


@pytest.mark.parametrize(
    ("context", "stdout", "stderr", "version_regex", "expected_match", "clean_environment"),
    [
        (
            "FFmpeg",
            "ffmpeg version 9.0.1\r\n",
            "",
            r"^ffmpeg version 9\.0\.1$",
            "ffmpeg version 9.0.1",
            False,
        ),
        (
            "ffprobe",
            "",
            "ffprobe version 9.0.1\r",
            r"^ffprobe version 9\.0\.1$",
            "ffprobe version 9.0.1",
            False,
        ),
        (
            "ImageMagick",
            "\r\nImageMagick 7.1.2-29\r\n",
            "",
            r"^ImageMagick 7\.1\.2-29$",
            "ImageMagick 7.1.2-29",
            False,
        ),
        (
            "cwebp",
            "",
            "cwebp 1.6.0\r",
            r"^cwebp 1\.6\.0$",
            "cwebp 1.6.0",
            False,
        ),
        (
            "Python runtime",
            "Python 3.12.10\r\n",
            "",
            r"^Python 3\.12\.\d+$",
            "Python 3.12.10",
            True,
        ),
    ],
)
def test_verifier_version_gate_normalizes_crlf_and_lone_cr_and_returns_match(
    context: str,
    stdout: str,
    stderr: str,
    version_regex: str,
    expected_match: str,
    clean_environment: bool,
) -> None:
    clean_argument = " -CleanEnvironment" if clean_environment else ""
    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$expectedClean = {'$true' if clean_environment else '$false'}; "
        "function Invoke-CheckedProcess { "
        "param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [hashtable]$Environment, [switch]$CleanEnvironment); "
        "if ($CleanEnvironment.IsPresent -ne $expectedClean) { throw 'clean environment was not preserved' }; "
        f"return [pscustomobject]@{{ ExitCode = 0; StdOut = {powershell_literal(stdout)}; StdErr = {powershell_literal(stderr)} }} "
        "}; "
        "$matched = Assert-VersionOutput "
        "-Path 'C:\\locked\\tool.exe' -ArgumentList @('--version') "
        f"-VersionRegex {powershell_literal(version_regex)} -Context {powershell_literal(context)}{clean_argument}; "
        f"if ($matched -cne {powershell_literal(expected_match)}) {{ throw ('unexpected matched version: ' + $matched) }}; "
        "'verifier-version-output-normalized'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "verifier-version-output-normalized"


def test_verifier_version_gate_keeps_contextual_mismatch_error() -> None:
    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        "function Invoke-CheckedProcess { "
        "param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [hashtable]$Environment, [switch]$CleanEnvironment); "
        "return [pscustomobject]@{ ExitCode = 0; StdOut = 'ffmpeg version 8.9.0'; StdErr = '' } "
        "}; "
        "$failure = $null; try { Assert-VersionOutput -Path 'C:\\locked\\ffmpeg.exe' -ArgumentList @('-version') "
        "-VersionRegex '^ffmpeg version 9\\.0\\.1$' -Context 'FFmpeg' | Out-Null } catch { $failure = $_ }; "
        "if ($null -eq $failure -or $failure.Exception.Message -cne 'FFmpeg did not report the locked version: C:\\locked\\ffmpeg.exe') { "
        "throw 'version mismatch lost its contextual error' }; "
        "'verifier-version-mismatch-rejected'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "verifier-version-mismatch-rejected"


def test_verifier_rife_interface_accepts_the_locked_usage_and_exit_code() -> None:
    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        "function Invoke-CheckedProcess { "
        "param($FilePath, [string[]]$ArgumentList, [int]$TimeoutSeconds, [int[]]$ExpectedExitCode = @(0)); "
        "if ($FilePath -cne 'C:\\locked\\rife-ncnn-vulkan.exe') { throw 'unexpected RIFE path' }; "
        "if (($ArgumentList -join '|') -cne '-h') { throw 'unexpected RIFE arguments' }; "
        "if ($TimeoutSeconds -ne 60) { throw 'unexpected RIFE timeout' }; "
        "if (($ExpectedExitCode -join ',') -cne '-1') { throw 'RIFE help exit code was not explicitly allowed' }; "
        "return [pscustomobject]@{ ExitCode = -1; StdOut = 'Usage: rife-ncnn-vulkan -0 infile -1 infile1 -o outfile [options]...'; StdErr = '' } "
        "}; "
        "$matched = Assert-RifeInterface -Path 'C:\\locked\\rife-ncnn-vulkan.exe' "
        "-UsageRegex '(?m)^Usage: rife-ncnn-vulkan -0 infile -1 infile1 -o outfile \\[options\\]\\.\\.\\.$'; "
        "if ($matched -cne 'Usage: rife-ncnn-vulkan -0 infile -1 infile1 -o outfile [options]...') { throw 'unexpected RIFE usage match' }; "
        "'verifier-rife-interface-accepted'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "verifier-rife-interface-accepted"


def test_verifier_requires_an_exact_tool_inventory_before_execution(tmp_path: Path) -> None:
    tool_directory = tmp_path / "candidate" / "tools" / "ffmpeg"
    tool_directory.mkdir(parents=True)
    expected_file = tool_directory / "bin" / "ffmpeg.exe"
    expected_file.parent.mkdir()
    expected_file.write_bytes(b"expected tool bytes")
    (tool_directory / "unexpected.txt").write_text("unexpected", encoding="utf-8")
    sha256 = hashlib.sha256(expected_file.read_bytes()).hexdigest()
    inventory_json = json.dumps(
        {"installedFiles": {"bin/ffmpeg.exe": {"size": expected_file.stat().st_size, "sha256": sha256}}}
    )

    result = run_setup_script(
        "$ErrorActionPreference = 'Stop'; "
        f". {powershell_literal(VERIFY_SCRIPT)} -QtPython {powershell_literal(Path(sys.executable))}; "
        f"$tool = {powershell_literal(inventory_json)} | ConvertFrom-Json; "
        f"$root = {powershell_literal(tool_directory)}; "
        "$failure = $null; try { Assert-InstalledToolInventory -ToolRoot $root -Tool $tool -Context 'FFmpeg' } catch { $failure = $_ }; "
        "if ($null -eq $failure -or $failure.Exception.Message -notmatch 'unexpected') { throw 'unlocked file was accepted' }; "
        "'inventory-rejected-before-execution'"
    )

    assert result.returncode == 0, result.stdout + result.stderr
    assert result.stdout.strip() == "inventory-rejected-before-execution"


def test_verifier_uses_an_alternate_tool_root_only_when_explicitly_passed(tmp_path: Path) -> None:
    alternate_root = tmp_path / "alternate-root"
    candidate_root = alternate_root / "staging-0123456789abcdef0123456789abcdef"
    candidate_root.mkdir(parents=True)
    implicit = subprocess.run(
        [
            powershell(), "-NoLogo", "-NoProfile", "-NonInteractive", "-File", str(VERIFY_SCRIPT),
            "-CandidateRoot", str(candidate_root), "-NoCurrentPointer", "-QtPython", str(sys.executable),
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )
    explicit = run_installed_toolchain_verifier(tool_root=alternate_root, candidate_root=candidate_root)

    assert implicit.returncode != 0
    assert "candidate path escapes tool root" in (implicit.stdout + implicit.stderr).casefold()
    assert explicit.returncode != 0
    assert "candidate path escapes tool root" not in (explicit.stdout + explicit.stderr).casefold()


def test_verifier_rejects_a_current_pointer_for_a_different_digest_before_candidate_execution(
    tmp_path: Path,
) -> None:
    tool_root = tmp_path / "tool-root"
    actual_digest = hashlib.sha256(LOCK_PATH.read_bytes() + MEDIA_LOCK.read_bytes()).hexdigest()
    wrong_digest = "0" * 64
    candidate = tool_root / "versions" / wrong_digest
    candidate.mkdir(parents=True)
    current_path = tool_root / "current.json"
    current_path.write_text(
        json.dumps({"lockDigest": actual_digest, "version": f"versions/{wrong_digest}"}),
        encoding="utf-8",
    )
    completed = subprocess.run(
        [
            powershell(),
            "-NoLogo",
            "-NoProfile",
            "-NonInteractive",
            "-File",
            str(VERIFY_SCRIPT),
            "-ToolRoot",
            str(tool_root),
            "-QtPython",
            str(sys.executable),
        ],
        cwd=REPO_ROOT,
        text=True,
        encoding="utf-8",
        errors="replace",
        capture_output=True,
        timeout=30,
        check=False,
    )

    assert completed.returncode != 0
    assert "current pointer version" in (completed.stdout + completed.stderr).casefold()
    assert not (candidate / "installed.json").exists()
    assert current_path.read_bytes() == json.dumps(
        {"lockDigest": actual_digest, "version": f"versions/{wrong_digest}"}
    ).encode("utf-8")

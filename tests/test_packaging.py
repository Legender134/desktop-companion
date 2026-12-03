import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import tomllib

import pytest
from PyInstaller.building.utils import format_binaries_and_datas
from setuptools import Distribution

from shiyi_desktop_pet import __version__
from shiyi_desktop_pet.product import PRODUCT_VERSION


def test_installer_always_creates_desktop_shortcut():
    installer = (
        Path(__file__).resolve().parents[1] / "packaging" / "installer.iss"
    ).read_text(encoding="utf-8")

    assert (
        "Name: {autodesktop}\\桌面灵伴; "
        "Filename: {app}\\DesktopCompanion.exe"
    ) in installer


def test_product_and_installer_versions_are_3_0_0():
    root = Path(__file__).resolve().parents[1]
    project = tomllib.loads((root / "pyproject.toml").read_text(encoding="utf-8"))
    installer = (root / "packaging" / "installer.iss").read_text(encoding="utf-8")

    assert __version__ == "3.0.0"
    assert PRODUCT_VERSION == "3.0.0"
    assert project["project"]["version"] == "3.0.0"
    assert "AppVersion=3.0.0" in installer
    assert "VersionInfoVersion=3.0.0.0" in installer


def test_installer_removes_the_bundled_ziling_directory_on_upgrade(repo_root):
    installer = (repo_root / "packaging" / "installer.iss").read_text(encoding="utf-8")
    install_delete = installer.partition("\n[InstallDelete]\n")[2]
    entries = install_delete.partition("\n[")[0].splitlines()

    assert [entry for entry in entries if entry.startswith("Type: filesandordirs;")] == [
        r"Type: filesandordirs; Name: {app}\_internal\resources\pets\ziling",
    ]


@pytest.mark.parametrize("multi_atlas", [False, True], ids=["current", "extra-atlas"])
def test_freezer_and_python_package_collect_only_release_resources(
    repo_root, tmp_path, release_pet_ids, multi_atlas,
):
    if multi_atlas:
        source = tmp_path / "multi-atlas-source"
        shutil.copytree(
            repo_root / "src/shiyi_desktop_pet/resources",
            source / "src/shiyi_desktop_pet/resources",
        )
        (source / "packaging").mkdir()
        shutil.copy2(repo_root / "packaging/DesktopCompanion.spec", source / "packaging")
        for filename in ("pyproject.toml", "THIRD_PARTY_NOTICES.md"):
            shutil.copy2(repo_root / filename, source)
        pack = source / "src/shiyi_desktop_pet/resources/pets/shiyi"
        manifest_path = pack / "pet.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        icon_atlas = manifest["atlases"][manifest["iconFrame"]["atlas"]]
        manifest["atlases"]["main2"] = {
            **icon_atlas,
            "path": "graphics-extra.webp",
        }
        manifest_path.write_text(json.dumps(manifest), encoding="utf-8")
        shutil.copy2(pack / icon_atlas["path"], pack / manifest["atlases"]["main2"]["path"])
        repo_root = source

    package = repo_root / "src" / "shiyi_desktop_pet"
    resources = package / "resources"
    expected = {"resources/app.ico"}
    for pet_id in release_pet_ids:
        pet_dir = resources / "pets" / pet_id
        manifest_path = pet_dir / "pet.json"
        manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
        prefix = pet_dir.relative_to(package).as_posix()
        expected.add(f"{prefix}/pet.json")
        expected.update(f"{prefix}/{atlas['path']}" for atlas in manifest["atlases"].values())
        expected.update(
            f"{prefix}/{action['audio']}"
            for action in manifest["actions"].values()
            if "audio" in action
        )

    class Collected(Exception):
        pass

    def inspect_analysis(scripts, *, datas, **options):
        assert Path(scripts[0]).is_file()
        collected = {
            Path(destination).as_posix(): Path(source)
            for destination, source in format_binaries_and_datas(datas)
        }
        assert collected.pop("THIRD_PARTY_NOTICES.md").is_file()
        assert collected == {name: package / name for name in expected}
        raise Collected

    spec = repo_root / "packaging" / "DesktopCompanion.spec"
    with pytest.raises(Collected):
        runpy.run_path(str(spec), init_globals={
            "SPECPATH": str(spec.parent), "workpath": str(tmp_path),
            "Analysis": inspect_analysis,
        })

    dist = Distribution()
    dist.parse_config_files([str(repo_root / "pyproject.toml")])
    build_py = dist.get_command_obj("build_py")
    build_py.ensure_finalized()
    # Include both tracked history images as a source manifest would.
    build_py.manifest_files = {
        "shiyi_desktop_pet": [str(path) for path in resources.rglob("*") if path.is_file()]
    }
    paths = build_py.find_data_files("shiyi_desktop_pet", str(package))
    assert {Path(path).relative_to(package).as_posix() for path in paths} == expected


@pytest.mark.skipif(os.name != "nt", reason="installed release verification uses Windows PowerShell")
@pytest.mark.parametrize("omit_songyu", [False, True], ids=["all-four", "missing-songyu"])
def test_installed_self_test_checks_exact_inventory(repo_root, release_pet_ids, omit_songyu):
    # Exercise the installed verifier's actual function using a captured-process
    # result. Loading only this function avoids running any installer actions.
    probe = """
    $ErrorActionPreference = 'Stop'
    $repoRoot = (Get-Location).Path
    $path = Join-Path $repoRoot 'scripts/verify_release.ps1'
    $tokens = $null
    $errors = $null
    $tree = [System.Management.Automation.Language.Parser]::ParseFile($path, [ref]$tokens, [ref]$errors)
    if ($errors.Count) { throw $errors[0] }
    $function = $tree.Find({ param($n) $n -is [System.Management.Automation.Language.FunctionDefinitionAst] -and $n.Name -eq 'Invoke-FrozenSelfTest' }, $true)
    . ([scriptblock]::Create($function.Extent.Text))
    function Invoke-CheckedProcess { [pscustomobject]@{ Stdout = $env:PET_TEST_REPORT } }
    Invoke-FrozenSelfTest -Directory $repoRoot
    """
    pets = [key for key in release_pet_ids if key != "songyu" or not omit_songyu]
    report = json.dumps({"ok": True, "webp_plugin": True, "pets": pets})
    powershell = shutil.which("pwsh.exe") or shutil.which("powershell.exe")
    result = subprocess.run(
        [powershell, "-NoProfile", "-NonInteractive", "-Command", probe], cwd=repo_root,
        env={**os.environ, "PET_TEST_REPORT": report}, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=30,
    )
    if omit_songyu:
        assert result.returncode != 0
        assert "unexpected pet inventory" in result.stderr
    else:
        assert result.returncode == 0, result.stderr
        assert report in result.stdout

# -*- mode: python ; coding: utf-8 -*-

import json
from pathlib import Path
from tempfile import NamedTemporaryFile
import tomllib

from PyInstaller.utils.hooks.qt import pyside6_library_info


repo_root = Path(SPECPATH).parent
source_root = repo_root / "src"
resource_root = source_root / "shiyi_desktop_pet" / "resources"

# A package's ``__main__.py`` cannot be executed as a plain script because its
# relative imports require package context. Generate a build-only launcher that
# imports the same public entry point used by ``python -m shiyi_desktop_pet``.
entry_script = Path(workpath) / ".generated" / "DesktopCompanion-entry.py"
entry_script.parent.mkdir(parents=True, exist_ok=True)
entry_script.write_text(
    "from shiyi_desktop_pet.app import main\n\nraise SystemExit(main())\n",
    encoding="utf-8",
)

required_plugin_names = {
    "qwindows.dll",
    "qico.dll",
    "qjpeg.dll",
    "qwebp.dll",
    "qmodernwindowsstyle.dll",
    "windowsmediaplugin.dll",
}
excluded_qt_library_prefixes = (
    "qt63d",
    "qt6charts",
    "qt6multimediawidgets",
    "qt6opengl",
    "qt6pdf",
    "qt6qml",
    "qt6quick",
    "qt6sql",
    "qt6test",
    "qt6svg",
    "qt6virtualkeyboard",
    "qt6webengine",
    "opengl32sw",
    "avcodec",
    "avformat",
    "avutil",
    "swscale",
    "swresample",
)


def required_plugins(plugin_type):
    return [
        item
        for item in pyside6_library_info.collect_plugins(plugin_type)
        if Path(item[0]).name.lower() in required_plugin_names
    ]


qt_plugins = (
    required_plugins("platforms")
    + required_plugins("imageformats")
    + required_plugins("styles")
    + required_plugins("multimedia")
)

with (repo_root / "pyproject.toml").open("rb") as project_file:
    package_data_excludes = tomllib.load(project_file)["tool"]["setuptools"][
        "exclude-package-data"
    ]["shiyi_desktop_pet"]
bundled_pet_ids = set(json.loads((repo_root / "packaging/bundled-pets.json").read_text(encoding="utf-8")))


def include_resource(path):
    relative = path.relative_to(resource_root.parent)
    if len(relative.parts) > 3 and relative.parts[1] == "pets" and relative.parts[2] not in bundled_pet_ids:
        return False
    if len(relative.parts) >= 2 and relative.parts[1] == "music":
        return False
    return not any(relative.match(pattern) for pattern in package_data_excludes)


resource_datas = [
    (str(path), str(path.parent.relative_to(resource_root.parent)))
    for path in sorted(resource_root.rglob("*"))
    if path.is_file() and include_resource(path)
]

webp_worker = source_root / "shiyi_desktop_pet" / "_native_webp"
webp_dll = webp_worker / "dc_webp.dll"
media_binaries = []
if webp_dll.is_file():
    destination = "shiyi_desktop_pet/_native_webp"
    media_binaries.append((str(webp_dll), destination))
    for notice in ("COPYING", "PATENTS"):
        resource_datas.append((str(webp_worker / notice), destination))
draw_dll = source_root / "shiyi_desktop_pet" / "_native_d3d11" / "dc_draw.dll"
if draw_dll.is_file():
    media_binaries.append((str(draw_dll), "shiyi_desktop_pet/_native_d3d11"))

a = Analysis(
    [str(entry_script)],
    pathex=[str(source_root)],
    binaries=qt_plugins + media_binaries,
    datas=[
        *resource_datas,
        (str(repo_root / "LICENSE"), "."),
        (str(repo_root / "THIRD_PARTY_NOTICES.md"), "."),
    ],
    hiddenimports=["PySide6.QtNetwork", "PySide6.QtMultimedia"],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "PySide6.Qt3DAnimation",
        "PySide6.Qt3DCore",
        "PySide6.Qt3DExtras",
        "PySide6.Qt3DInput",
        "PySide6.Qt3DLogic",
        "PySide6.Qt3DRender",
        "PySide6.QtCharts",
        "PySide6.QtMultimediaWidgets",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtQuickControls2",
        "PySide6.QtQuickTest",
        "PySide6.QtQuickWidgets",
        "PySide6.QtSql",
        "PySide6.QtTest",
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineQuick",
        "PySide6.QtWebEngineWidgets",
    ],
    noarchive=False,
    optimize=0,
)

# The standard PySide6 hooks collect every plugin in a plugin category. Keep
# Qt plugins focused on the desktop pet runtime while preserving full Python
# stdlib, OpenSSL/HTTPS, and Qt translations (no artificial 100 MiB cap).
a.binaries = type(a.binaries)(
    item
    for item in a.binaries
    if (
        (
            "PySide6/plugins/" not in item[0].replace("\\", "/")
            or Path(item[0]).name.lower() in required_plugin_names
        )
        and not Path(item[0]).name.lower().startswith(excluded_qt_library_prefixes)
    )
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DesktopCompanion",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    uac_admin=False,
    icon=str(resource_root / "app.ico"),
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DesktopCompanion",
)

# The installer lays down this ownership list with the distribution.
# The updater replaces it after each successful CAS update.
dist_dir = Path(coll.name)
installed_manifest = dist_dir / ".installed-manifest.json"
managed_files = sorted(
    path.relative_to(dist_dir).as_posix()
    for path in dist_dir.rglob("*")
    if path.is_file() and path != installed_manifest
)
with NamedTemporaryFile(mode="w", dir=dist_dir, suffix=".tmp", encoding="utf-8", delete=False) as stream:
    temporary_manifest = Path(stream.name)
    json.dump({"files": managed_files}, stream, ensure_ascii=False, separators=(",", ":"))
try:
    temporary_manifest.replace(installed_manifest)
finally:
    temporary_manifest.unlink(missing_ok=True)

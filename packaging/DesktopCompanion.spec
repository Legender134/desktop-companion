# -*- mode: python ; coding: utf-8 -*-

from pathlib import Path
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
    "libcrypto",
    "libssl",
    "_ssl",
    "_hashlib",
    "_decimal",
    "_lzma",
    "_bz2",
    "unicodedata",
    "pyexpat",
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

resource_datas = [
    (str(path), str(path.parent.relative_to(resource_root.parent)))
    for path in sorted(resource_root.rglob("*"))
    if path.is_file()
    and not any(
        path.relative_to(resource_root.parent).match(pattern) for pattern in package_data_excludes
    )
]

a = Analysis(
    [str(entry_script)],
    pathex=[str(source_root)],
    binaries=qt_plugins,
    datas=[
        *resource_datas,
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
        "unittest",
        "pydoc",
        "doctest",
        "pdb",
        "xmlrpc",
        "tarfile",
        "ftplib",
        "imaplib",
        "poplib",
        "smtplib",
    ],
    noarchive=False,
    optimize=1,
)

# The standard PySide6 hooks collect every plugin and translation. Keep the
# runtime deliberately narrow after hook processing (keeping the installer under
# 100 MiB while using stdlib HTTP + built-in _sha2 for update/feedback and
# Simplified Chinese UI translations).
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
a.datas = type(a.datas)(
    item
    for item in a.datas
    if (
        "PySide6/translations/" not in item[0].replace("\\", "/")
        or "zh_cn" in Path(item[0]).name.lower()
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

# -*- mode: python ; coding: utf-8 -*-
import os
from pathlib import Path

import musicdl as musicdl_package
from PyInstaller.utils.hooks import collect_all


example_dir = Path(SPECPATH).resolve()
project_root = example_dir.parents[1]
musicdl_search_root = str(Path(musicdl_package.__file__).resolve().parent.parent)
icon_path = example_dir / "assets" / "listening-cat.ico"
version_file = os.environ.get("MUSICDL_VERSION_FILE") or None

musicdl_datas, musicdl_binaries, musicdl_hiddenimports = collect_all("musicdl")

datas = [
    (str(example_dir / "static"), "static"),
    (str(icon_path), "assets"),
]
datas += musicdl_datas

binaries = musicdl_binaries
hiddenimports = musicdl_hiddenimports + [
    "app",
    "webview.platforms.edgechromium",
    "webview.platforms.winforms",
]

a = Analysis(
    ["desktop.py"],
    pathex=[str(example_dir), str(project_root), musicdl_search_root],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "tkinter",
        "PyQt5",
        "PyQt6",
        "PySide2",
        "PySide6",
        "gtk",
        "gi",
    ],
    noarchive=False,
    optimize=1,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name="MusicDL",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    upx_exclude=[],
    runtime_tmpdir=None,
    console=False,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=str(icon_path),
    version=version_file,
)

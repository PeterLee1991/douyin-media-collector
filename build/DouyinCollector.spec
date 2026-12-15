# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller 打包配置：便携版（onedir，不含 Python 环境）。

用法：
    pyinstaller --noconfirm --clean --distpath dist\portable --workpath build\_work build\DouyinCollector.spec
"""
import os

from PyInstaller.utils.hooks import collect_all

ROOT = os.path.abspath(os.path.join(os.path.dirname(SPEC), ".."))   # noqa: F821
ICON = os.path.join(ROOT, "build", "app.ico")
VERSION = os.path.join(ROOT, "build", "version_info.txt")
ENTRY = os.path.join(ROOT, "main.py")

datas, binaries, hiddenimports = [], [], []
for pkg in ("playwright",):
    d, b, h = collect_all(pkg)
    datas += d
    binaries += b
    hiddenimports += h

hiddenimports += ["PIL._tkinter_finder", "app.imagefmt"]

EXCLUDES = ["numpy", "pandas", "matplotlib", "scipy", "pytest", "IPython"]

a = Analysis(
    [ENTRY],
    pathex=[ROOT],
    binaries=binaries,
    datas=datas,
    hiddenimports=hiddenimports,
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=EXCLUDES,
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="DouyinCollector",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
    disable_windowed_traceback=False,
    icon=ICON,
    version=VERSION,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="DouyinCollector",
)

# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for lean onefile root launcher (<= 10 MB, excludes Tcl/Tk, upx=False)."""

a = Analysis(
    ['launcher.py'],
    pathex=[],
    binaries=[],
    datas=[],
    hiddenimports=[],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        'tkinter', '_tkinter', 'customtkinter', 'numpy', 'faster_whisper',
        'pytest', 'PIL', 'setuptools', 'pkg_resources', 'pygments', 'difflib',
    ],
    noarchive=False,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    a.binaries,
    a.datas,
    [],
    name='LiveInterpreter_Launcher',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # EDR hygiene
    console=False,
)

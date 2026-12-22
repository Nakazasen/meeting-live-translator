# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for main app (unpacked noarchive=True for minimal CAS delta patches, upx=False for EDR hygiene)."""

from PyInstaller.utils.hooks import collect_data_files, collect_dynamic_libs

a = Analysis(
    ['main.py'],
    pathex=[],
    binaries=[
        *collect_dynamic_libs('uiautomation'),
    ],
    datas=[
        ('release.json', '.'),
        ('update_sources.default.json', '.'),
        ('glossary.example.json', '.'),
        *collect_data_files('customtkinter'),
        *collect_data_files('uiautomation'),
    ],
    hiddenimports=['uiautomation', 'comtypes', 'comtypes.stream', 'customtkinter', 'httpx', 'numpy'],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=['pytest', 'matplotlib', 'scipy', 'pandas', 'torch', 'IPython', 'notebook', 'playwright'],
    noarchive=True,  # CRITICAL: keep .pyc unpacked as individual CAS blobs for tiny .mpdelta patches
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='LiveInterpreter',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,  # CRITICAL: never pack with UPX (reduces EDR/antivirus false positives)
    console=False,
)
coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    name='LiveInterpreter',
)

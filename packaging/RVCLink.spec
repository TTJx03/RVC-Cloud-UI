# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the RVCLink Windows client (one-dir, windowed).

Build on Windows (PyInstaller cannot cross-build a Windows exe from
Linux)::

    py -m pip install -r requirements-client.txt
    py packaging/build_exe.py            # recommended wrapper
    # or directly:
    py -m PyInstaller --noconfirm --clean packaging/RVCLink.spec

Output: dist/RVCLink/RVCLink.exe (double-click to run; keep the whole
dist/RVCLink directory together).  Drop an icon at packaging/icon.ico
(or ./icon.ico next to this spec's parent) and it is picked up
automatically; without one the default PyInstaller icon is used.

The client+common packages are collected as modules; server/+common/
are *also* bundled as data files so the frozen client's one-click
deploy can upload them to the cloud host (client/cloud.py resolves
SRC_ROOT to sys._MEIPASS when frozen).
"""

import os

# SPECPATH is provided by PyInstaller: the directory containing this file.
OUTPUT_ROOT = os.path.abspath(os.path.join(SPECPATH, ".."))
SRC_DIR = os.path.join(OUTPUT_ROOT, "src")

_icon_candidates = [
    os.path.join(OUTPUT_ROOT, "assets", "app.ico"),
    os.path.join(SPECPATH, "icon.ico"),
    os.path.join(OUTPUT_ROOT, "icon.ico"),
]
ICON = next((p for p in _icon_candidates if os.path.isfile(p)), None)
if ICON is None:
    # Binary files cannot be pushed via the GitHub connector; the icon is
    # embedded base64 in src/client_qt/app_icon.py. Materialize it here.
    try:
        import base64 as _b64
        import sys as _sys
        _sys.path.insert(0, SRC_DIR)
        from client_qt.app_icon import ICON_ICO_B64
        _gen = os.path.join(SPECPATH, "icon.ico")
        with open(_gen, "wb") as _f:
            _f.write(_b64.b64decode(ICON_ICO_B64))
        ICON = _gen
    except Exception:
        ICON = None

# CustomTkinter ships theme JSON assets that must be collected.
from PyInstaller.utils.hooks import collect_data_files
datas = collect_data_files("customtkinter") + [
    (os.path.join(SRC_DIR, "server"), "server"),
    (os.path.join(SRC_DIR, "common"), "common"),
]
if ICON:
    datas.append((ICON, "."))

a = Analysis(
    [os.path.join(SRC_DIR, "run_client.py")],
    pathex=[SRC_DIR],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "client.app",
        "client.cloud",
        "client.config",
        "client.protocol_client",
        "client.ssh_parse",
        "common.protocol",
        "sounddevice",
        "soundcard",
        "paramiko",
        "soxr",
        "numpy",
        "customtkinter",
        "darkdetect",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        # Server-only modules ship as data (for upload), not as imports.
        "server.rvc_server",
        "server.engine",
        "server.rvc_engine_adapter",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="RVCLink",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,  # windowed GUI app, no console window
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
    icon=ICON,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=False,
    upx_exclude=[],
    name="RVCLink",
)

# -*- mode: python ; coding: utf-8 -*-
"""PyInstaller spec for the PySide6 RVCLink client (one-dir, windowed).

Build on Windows (PyInstaller cannot cross-build from Linux)::

    py -m pip install -r requirements-qt.txt
    py -m PyInstaller --noconfirm --clean packaging/RVCLinkQt.spec

Output: dist/RVCLinkQt/RVCLinkQt.exe.  The Tkinter build
(packaging/RVCLink.spec) is untouched and remains buildable.

server/+common/ are bundled as data files so the one-click deploy
can upload them (client/cloud.py resolves SRC_ROOT to sys._MEIPASS
when frozen), exactly as in the Tkinter spec.
"""

import os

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

datas = [
    (os.path.join(SRC_DIR, "server"), "server"),
    (os.path.join(SRC_DIR, "common"), "common"),
]
if ICON:
    datas.append((ICON, "."))

a = Analysis(
    [os.path.join(SRC_DIR, "run_client_qt.py")],
    pathex=[SRC_DIR],
    binaries=[],
    datas=datas,
    hiddenimports=[
        "client_qt.main",
        "client_qt.window",
        "client_qt.adapter",
        "client_qt.theme",
        "client.app",  # non-UI helpers only; tkinter stubbed if absent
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
        "PySide6.QtCore",
        "PySide6.QtGui",
        "PySide6.QtWidgets",
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=[],
    excludes=[
        "server.rvc_server",
        "server.engine",
        "server.rvc_engine_adapter",
        # Qt modules the UI does not use; keep the bundle lean.
        "PySide6.QtWebEngineCore",
        "PySide6.QtWebEngineWidgets",
        "PySide6.QtQml",
        "PySide6.QtQuick",
        "PySide6.QtMultimedia",
    ],
    noarchive=False,
)

pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name="RVCLinkQt",
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=False,
    console=False,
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
    name="RVCLinkQt",
)

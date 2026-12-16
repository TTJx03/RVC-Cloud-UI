"""Frozen/source entry point for the PySide6 RVCLink client.

Separate from ``run_client.py`` (Tkinter/CustomTkinter), which is
untouched.  Works as ``python src/run_client_qt.py`` and as the
PyInstaller entry in ``packaging/RVCLinkQt.spec``.
"""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from client_qt.main import main

if __name__ == "__main__":
    raise SystemExit(main())

"""Frozen/source entry point for the RVCLink client.

Works both ways without relying on the current working directory:

* source:  ``python src/run_client.py`` or ``cd src && python -m client.app``
* frozen:  PyInstaller entry script (see ``packaging/RVCLink.spec``);
  the ``client``/``common`` packages are collected as modules and
  ``server``/``common`` are additionally bundled as data files so the
  one-click deploy can upload them (see ``client/cloud.py`` SRC_ROOT).
"""

from __future__ import annotations

import sys
from pathlib import Path

if not getattr(sys, "frozen", False):
    sys.path.insert(0, str(Path(__file__).resolve().parent))

from client.app import main

if __name__ == "__main__":
    raise SystemExit(main())

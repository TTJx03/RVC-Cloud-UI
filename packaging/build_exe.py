#!/usr/bin/env python3
"""Build the RVCLink Windows EXE with PyInstaller.

Run this **on Windows** (PyInstaller cannot cross-build a Windows
executable from Linux/macOS)::

    py -m pip install -r requirements-client.txt
    py packaging/build_exe.py

or simply double-click ``build_windows.bat`` in the output root.
The GitHub Actions workflow ``.github/workflows/build-windows-exe.yml``
does the same on a ``windows-latest`` runner and uploads
``RVCLink-win64.zip`` as a build artifact.

Output: ``dist/RVCLink/RVCLink.exe`` plus ``dist/RVCLink-win64.zip``
(the whole one-dir bundle zipped for distribution).

With ``--qt`` the PySide6 client is built instead
(``packaging/RVCLinkQt.spec`` + ``requirements-qt.txt``), producing
``dist/RVCLinkQt/RVCLinkQt.exe`` plus ``dist/RVCLinkQt-win64.zip``.

Options:
    --qt             build the PySide6 client instead of Tkinter
    --skip-install   do not pip-install the requirements file first
    --dry-run        print the commands that would run, then exit
"""

from __future__ import annotations

import argparse
import platform
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path

OUTPUT_ROOT = Path(__file__).resolve().parent.parent
SPEC = OUTPUT_ROOT / "packaging" / "RVCLink.spec"
REQUIREMENTS = OUTPUT_ROOT / "requirements-client.txt"
QT_SPEC = OUTPUT_ROOT / "packaging" / "RVCLinkQt.spec"
QT_REQUIREMENTS = OUTPUT_ROOT / "requirements-qt.txt"
DIST_DIR = OUTPUT_ROOT / "dist"
APP_DIR = DIST_DIR / "RVCLink"
ZIP_PATH = DIST_DIR / "RVCLink-win64.zip"
QT_APP_DIR = DIST_DIR / "RVCLinkQt"
QT_ZIP_PATH = DIST_DIR / "RVCLinkQt-win64.zip"


def run(command: list, dry_run: bool = False) -> None:
    print("+", " ".join(str(part) for part in command), flush=True)
    if dry_run:
        return
    subprocess.run([str(part) for part in command],
                   cwd=OUTPUT_ROOT, check=True)


def main(argv=None) -> int:
    # Windows runners may default stdout to a legacy code page; never let
    # a print crash the build with UnicodeEncodeError.
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--qt", action="store_true",
                        help="build the PySide6 client "
                             "(packaging/RVCLinkQt.spec, "
                             "requirements-qt.txt) instead of Tkinter")
    parser.add_argument("--skip-install", action="store_true",
                        help="skip pip install of the requirements file")
    parser.add_argument("--dry-run", action="store_true",
                        help="print commands without executing them")
    args = parser.parse_args(argv)

    if args.qt:
        spec, requirements = QT_SPEC, QT_REQUIREMENTS
        app_dir, zip_path = QT_APP_DIR, QT_ZIP_PATH
        exe_name = "RVCLinkQt.exe"
    else:
        spec, requirements = SPEC, REQUIREMENTS
        app_dir, zip_path = APP_DIR, ZIP_PATH
        exe_name = "RVCLink.exe"

    if platform.system() != "Windows" and not args.dry_run:
        print(
            "Error: PyInstaller cannot cross-build a Windows exe on "
            f"{platform.system()}.\n"
            "Run this script on Windows, or use the GitHub Actions "
            "workflow .github/workflows/build-windows-exe.yml on "
            "windows-latest. Use --dry-run to preview the commands.",
            file=sys.stderr,
        )
        return 2

    if not args.skip_install:
        run([sys.executable, "-m", "pip", "install", "--upgrade",
             "-r", requirements], dry_run=args.dry_run)
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
         spec], dry_run=args.dry_run)

    if args.dry_run:
        print(f"dry-run: would zip {app_dir} -> {zip_path}")
        return 0

    exe = app_dir / exe_name
    if not exe.is_file():
        print(f"Error: build finished but {exe} was not found",
              file=sys.stderr)
        return 1
    if zip_path.exists():
        zip_path.unlink()
    with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(app_dir.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(DIST_DIR).as_posix())
    print(f"Build complete: {exe}")
    print(f"Package:        {zip_path} ({zip_path.stat().st_size} bytes)")
    print(f"Unzip and run {app_dir.name}/{exe_name} "
          f"(keep the whole {app_dir.name} folder intact).")
    if shutil.which("explorer"):
        pass  # no GUI side effects; paths above are enough
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

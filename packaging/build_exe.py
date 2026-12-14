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

Options:
    --skip-install   do not pip-install requirements-client.txt first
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
DIST_DIR = OUTPUT_ROOT / "dist"
APP_DIR = DIST_DIR / "RVCLink"
ZIP_PATH = DIST_DIR / "RVCLink-win64.zip"


def run(command: list, dry_run: bool = False) -> None:
    print("+", " ".join(str(part) for part in command), flush=True)
    if dry_run:
        return
    subprocess.run([str(part) for part in command],
                   cwd=OUTPUT_ROOT, check=True)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--skip-install", action="store_true",
                        help="skip pip install -r requirements-client.txt")
    parser.add_argument("--dry-run", action="store_true",
                        help="print commands without executing them")
    args = parser.parse_args(argv)

    if platform.system() != "Windows" and not args.dry_run:
        print(
            "错误: PyInstaller 不能在 "
            f"{platform.system()} 上交叉编译 Windows exe。\n"
            "请在 Windows 上运行本脚本, 或使用 GitHub Actions 工作流 "
            ".github/workflows/build-windows-exe.yml 在 windows-latest "
            "上构建。用 --dry-run 可预览将要执行的命令。",
            file=sys.stderr,
        )
        return 2

    if not args.skip_install:
        run([sys.executable, "-m", "pip", "install", "--upgrade",
             "-r", REQUIREMENTS], dry_run=args.dry_run)
    run([sys.executable, "-m", "PyInstaller", "--noconfirm", "--clean",
         SPEC], dry_run=args.dry_run)

    if args.dry_run:
        print(f"dry-run: would zip {APP_DIR} -> {ZIP_PATH}")
        return 0

    exe = APP_DIR / "RVCLink.exe"
    if not exe.is_file():
        print(f"错误: 构建结束但未找到 {exe}", file=sys.stderr)
        return 1
    if ZIP_PATH.exists():
        ZIP_PATH.unlink()
    with zipfile.ZipFile(ZIP_PATH, "w", zipfile.ZIP_DEFLATED) as archive:
        for path in sorted(APP_DIR.rglob("*")):
            if path.is_file():
                archive.write(path, path.relative_to(DIST_DIR).as_posix())
    print(f"构建完成: {exe}")
    print(f"分发包:   {ZIP_PATH} ({ZIP_PATH.stat().st_size} bytes)")
    print("把 zip 发给用户, 解压后双击 RVCLink/RVCLink.exe 即可运行 "
          "(整个 RVCLink 目录需保持完整)。")
    if shutil.which("explorer"):
        pass  # no GUI side effects; paths above are enough
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

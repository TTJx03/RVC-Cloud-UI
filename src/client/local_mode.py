"""Local mode: run the same RVCLink server on this PC.

The user picks a local RVC package root (like the official
Realtime VST plugin's RVC ROOT); we auto-detect its Python
(runtime/python.exe first), then launch the bundled server code
with that interpreter, listening on the LAN so a phone or other
device can connect.  No SSH tunnel, same protocol.
"""
import os
import secrets
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

LOCAL_PORT = 8765


def validate_rvc_root(root):
    root = Path(root)
    missing = [rel for rel in ("infer/rtrvc.py", "configs/config.py")
               if not (root / rel).is_file()]
    return missing


def detect_python(root):
    root = Path(root)
    for rel in ("runtime/python.exe", ".venv/Scripts/python.exe",
                "venv/Scripts/python.exe", "python.exe",
                "runtime/bin/python", ".venv/bin/python"):
        candidate = root / rel
        if candidate.is_file():
            return str(candidate)
    return ""


def lan_ip():
    try:
        sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sock.connect(("8.8.8.8", 80))
        ip = sock.getsockname()[0]
        sock.close()
        return ip
    except OSError:
        return "127.0.0.1"


def _bundled_server_dir():
    """Directory holding server/+common/ in dev tree or PyInstaller."""
    candidates = []
    meipass = getattr(sys, "_MEIPASS", None)
    if meipass:
        candidates.append(Path(meipass))
    candidates.append(Path(__file__).resolve().parent.parent)
    for base in candidates:
        if (base / "server" / "rvc_server.py").is_file():
            return base
    return None


def prepare_local_server_dir():
    """Copy bundled server code to a writable dir; return its path."""
    src = _bundled_server_dir()
    if src is None:
        raise RuntimeError("找不到内置服务端代码")
    from client.config import app_base_dir
    dest = app_base_dir() / "local-server"
    for name in ("server", "common"):
        target = dest / "src" / name
        if target.exists():
            shutil.rmtree(target)
        shutil.copytree(src / name, target,
                        ignore=shutil.ignore_patterns("__pycache__"))
    (dest / "models").mkdir(parents=True, exist_ok=True)
    return dest


class LocalServer:
    def __init__(self):
        self.proc = None
        self.token = ""
        self.port = LOCAL_PORT
        self.root = ""
        self.python = ""

    @property
    def running(self):
        return self.proc is not None and self.proc.poll() is None

    def start(self, root, python=""):
        if self.running:
            return "本地服务已在运行"
        missing = validate_rvc_root(root)
        if missing:
            raise RuntimeError(
                "所选目录不是完整的 RVC 包，缺少: " + ", ".join(missing))
        python = python or detect_python(root)
        if not python or not Path(python).is_file():
            raise RuntimeError(
                "未自动识别到 Python 环境，请手动选择包内的 python.exe")
        work = prepare_local_server_dir()
        self.token = secrets.token_hex(16)
        token_file = work / "token.txt"
        token_file.write_text(self.token, encoding="utf-8")
        env = dict(os.environ)
        env["RVC_PACKAGE_ROOT"] = str(root)
        env["PYTHONPATH"] = str(work / "src")
        log_path = work / "local-server.log"
        log = open(log_path, "ab")
        creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0)
        try:
            # Bootstrap via -c: the package runtime python may use a
            # ._pth isolated path that ignores PYTHONPATH.
            bootstrap = (
                "import sys; sys.path.insert(0, %r); "
                "from server.rvc_server import main; "
                "raise SystemExit(main())" % str(work / "src"))
            self.proc = subprocess.Popen(
                [python, "-c", bootstrap,
                 "--host", "0.0.0.0", "--port", str(self.port),
                 "--token-file", str(token_file),
                 "--models-dir", str(
                     Path(root) / "assets" / "weights"
                     if (Path(root) / "assets" / "weights").is_dir()
                     else work / "models"),
                 "--rvc-package-root", str(root)],
                cwd=str(work), env=env, stdout=log, stderr=log,
                creationflags=creationflags)
        finally:
            log.close()
        self.root, self.python = str(root), python
        # Do not report success until the port actually accepts: a
        # port clash or import error otherwise looks like a running
        # service in the UI while nothing is listening.
        deadline = time.monotonic() + 15.0
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                tail = ""
                try:
                    tail = log_path.read_bytes()[-800:].decode(
                        "utf-8", "replace").strip()
                except OSError:
                    pass
                self.proc = None
                raise RuntimeError(
                    "本地服务启动失败 (进程已退出)"
                    + (f":\n{tail}" if tail else ""))
            try:
                with socket.create_connection(
                        ("127.0.0.1", self.port), timeout=0.5):
                    return f"本地服务已启动: {lan_ip()}:{self.port}"
            except OSError:
                time.sleep(0.2)
        self.stop()
        raise RuntimeError(
            f"本地服务 15 秒内未监听 {self.port} 端口, 已停止; "
            f"日志: {log_path}")

    def stop(self):
        if self.proc is not None:
            if self.proc.poll() is None:
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
            self.proc = None
        return "本地服务已停止"

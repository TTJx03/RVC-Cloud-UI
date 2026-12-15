"""SSH deployment / tunnel helpers for the 云端 page (paramiko, optional).

paramiko is an optional dependency: importing this module never fails,
but calling into it without paramiko raises :class:`CloudError` with an
install hint the GUI can show verbatim.

SSH host-key policy
-------------------
System and user ``known_hosts`` files are loaded first.  An unknown
host key is **rejected by default**; the GUI passes a
``confirm_host_key`` callback that shows the fingerprint and lets the
user explicitly trust it (TOFU), after which the key is appended to
``~/.ssh/known_hosts``.  A *changed* key for a known host always fails
(paramiko raises ``BadHostKeyException``) — that is never auto-accepted.
"""

from __future__ import annotations

import errno
import ipaddress
import json
import os
import re
import shlex
import socket
import sys
import threading
import time
from pathlib import Path, PurePosixPath
from typing import Callable, Dict, Iterable, List, Optional, Tuple

try:
    import paramiko
except ImportError:  # optional dependency
    paramiko = None  # type: ignore[assignment]

DEFAULT_INSTALL_DIR = "/root/autodl-tmp/rvc-cloud"
DEFAULT_SERVER_PORT = 8765

# Frozen (PyInstaller) builds bundle server/ + common/ as data files next
# to the executable payload (sys._MEIPASS); in a source checkout they live
# under src/.  Either way SRC_ROOT/server and SRC_ROOT/common exist, which
# is what the one-click deploy uploads.  No reliance on the cwd.
if getattr(sys, "frozen", False):
    SRC_ROOT = Path(getattr(sys, "_MEIPASS", Path(sys.executable).resolve().parent))
else:
    SRC_ROOT = Path(__file__).resolve().parent.parent  # .../src

# ---------------------------------------------------------------------------
# GPU type / ModelScope RVC packages
# ---------------------------------------------------------------------------
# Keep the GPU-type strings in sync with client/config.py (unit-tested).
GPU_TYPE_NORMAL = "普通 Nvidia"
GPU_TYPE_50 = "50 系"
GPU_TYPES = [GPU_TYPE_NORMAL, GPU_TYPE_50]
DEFAULT_GPU_TYPE = GPU_TYPE_NORMAL

MODELSCOPE_PACKAGE_URL_NORMAL = (
    "https://www.modelscope.cn/models/TTJX03/rvc-windows-packages"
    "/resolve/master/RVC20260723Nvidia.7z"
)
MODELSCOPE_PACKAGE_URL_50 = (
    "https://www.modelscope.cn/models/TTJX03/rvc-windows-packages"
    "/resolve/master/RVC20260723Nvidia50x0.7z"
)
MODELSCOPE_PACKAGES: Dict[str, Dict[str, str]] = {
    GPU_TYPE_NORMAL: {
        "gpu_type": GPU_TYPE_NORMAL,
        "url": MODELSCOPE_PACKAGE_URL_NORMAL,
        "filename": "RVC20260723Nvidia.7z",
    },
    GPU_TYPE_50: {
        "gpu_type": GPU_TYPE_50,
        "url": MODELSCOPE_PACKAGE_URL_50,
        "filename": "RVC20260723Nvidia50x0.7z",
    },
}


def normalize_gpu_type(value: object) -> str:
    """Canonicalise a GPU-type value to one of :data:`GPU_TYPES`."""
    text = str(value or "").strip()
    if text in GPU_TYPES:
        return text
    lowered = text.lower().replace(" ", "")
    if lowered in ("50系", "50", "nvidia50", "50x0", "rtx50", "50series"):
        return GPU_TYPE_50
    return DEFAULT_GPU_TYPE


def package_for_gpu_type(gpu_type: object) -> Dict[str, str]:
    """Return ``{gpu_type, url, filename}`` for the selected GPU type."""
    return dict(MODELSCOPE_PACKAGES[normalize_gpu_type(gpu_type)])


# RTX 5050/5060/5070/5080/5090 (incl. Ti / D variants) -> 50 系 package.
_GPU_50_RE = re.compile(r"\b(?:RTX\s*)?50[5-9]0\b", re.IGNORECASE)


def recommend_gpu_type(gpu_name_or_output: object) -> str:
    """Recommend a package type from an ``nvidia-smi`` GPU name/output.

    Pure function: ``"NVIDIA GeForce RTX 4090 D"`` -> 普通 Nvidia,
    ``"NVIDIA GeForce RTX 5090"`` -> 50 系.  Empty/unknown input falls
    back to 普通 Nvidia.  This is only a recommendation — the user's
    manual selection in the GUI always wins during deployment.
    """
    text = str(gpu_name_or_output or "")
    return GPU_TYPE_50 if _GPU_50_RE.search(text) else GPU_TYPE_NORMAL


class CloudError(Exception):
    """User-readable cloud/SSH failure."""


def paramiko_available() -> bool:
    return paramiko is not None


def _require_paramiko() -> None:
    if paramiko is None:
        raise CloudError(
            "未安装 paramiko, 无法使用 SSH 部署/隧道功能。\n"
            "请在客户端环境执行: pip install paramiko"
        )


class _ConfirmHostKeyPolicy:
    """paramiko MissingHostKeyPolicy with an explicit user confirmation."""

    def __init__(self, confirm: Optional[Callable[[str, str, str], bool]]):
        self._confirm = confirm

    def missing_host_key(self, client, hostname, key):  # paramiko API
        fingerprint = key.get_fingerprint().hex(":")
        if self._confirm is None or not self._confirm(hostname, key.get_name(), fingerprint):
            raise CloudError(
                f"未知 SSH 主机密钥 ({hostname}, {key.get_name()}, "
                f"SHA256 指纹 {fingerprint}), 已拒绝连接。"
                "请核对云厂商控制台显示的指纹后再信任。"
            )
        client.get_host_keys().add(hostname, key.get_name(), key)
        known_hosts = Path.home() / ".ssh" / "known_hosts"
        try:
            known_hosts.parent.mkdir(parents=True, exist_ok=True)
            client.save_host_keys(str(known_hosts))
        except OSError:
            pass  # trusting for this session only is still useful


def ssh_connect(
    host: str,
    port: int = 22,
    user: str = "root",
    password: str = "",
    key_path: str = "",
    timeout: float = 15.0,
    confirm_host_key: Optional[Callable[[str, str, str], bool]] = None,
):
    """Open an SSH connection honouring the host-key policy above."""
    _require_paramiko()
    if not host:
        raise CloudError("请先填写云端主机地址")
    client = paramiko.SSHClient()
    client.load_system_host_keys()
    user_known_hosts = Path.home() / ".ssh" / "known_hosts"
    if user_known_hosts.is_file():
        try:
            client.load_host_keys(str(user_known_hosts))
        except OSError:
            pass
    client.set_missing_host_key_policy(_ConfirmHostKeyPolicy(confirm_host_key))
    kwargs = dict(
        hostname=host, port=int(port), username=user or "root",
        timeout=timeout, banner_timeout=timeout, auth_timeout=timeout,
        look_for_keys=not bool(password),
        allow_agent=not bool(password),
    )
    if key_path:
        expanded = os.path.expanduser(key_path)
        if not Path(expanded).is_file():
            raise CloudError(f"私钥文件不存在: {key_path}")
        kwargs["key_filename"] = expanded
    if password:
        kwargs["password"] = password
    try:
        client.connect(**kwargs)
    except CloudError:
        raise
    except Exception as exc:  # paramiko raises many concrete types
        raise CloudError(f"SSH 连接失败 ({user}@{host}:{port}): {exc}") from exc
    return client


# AutoDL images put Python in /root/miniconda3/bin, which is NOT on PATH
# in non-login SSH shells (verified live 2026-12-14: `python3` -> command
# not found).  Prefix every remote command so python3/pip resolve there
# first; harmless on hosts where those dirs do not exist.
REMOTE_ENV_PREFIX = 'export PATH="/root/miniconda3/bin:/opt/conda/bin:$PATH"; '


def _run(client, command: str, timeout: float = 120.0) -> tuple:
    _stdin, stdout, stderr = client.exec_command(
        REMOTE_ENV_PREFIX + command, timeout=timeout)
    out = stdout.read().decode("utf-8", "replace")
    err = stderr.read().decode("utf-8", "replace")
    code = stdout.channel.recv_exit_status()
    return code, out, err


def _run_checked(client, command: str, what: str, timeout: float = 300.0) -> str:
    code, out, err = _run(client, command, timeout=timeout)
    if code != 0:
        raise CloudError(f"{what}失败 (退出码 {code}):\n{(err or out).strip()[-2000:]}")
    return out


def _run_streaming(client, command: str, what: str,
                   log: Callable[[str], None],
                   timeout: float = 3600.0) -> Tuple[int, str]:
    """Run a long remote command, streaming throttled progress to ``log``.

    Used for the ModelScope download / extraction / pip installs, which
    can take many minutes.  Returns ``(exit_code, tail_of_output)``;
    the caller decides whether a non-zero code is fatal.  Progress
    lines (curl/wget percentages) are logged at most every 2 seconds.
    """
    _stdin, stdout, _stderr = client.exec_command(
        REMOTE_ENV_PREFIX + command, timeout=timeout)
    channel = stdout.channel
    channel.settimeout(5.0)
    deadline = time.monotonic() + timeout
    buffer = b""
    tail: List[str] = []
    last_logged = 0.0
    last_line = ""
    while True:
        if time.monotonic() > deadline:
            channel.close()
            raise CloudError(f"{what}超时 (>{int(timeout)} 秒), 已中断。"
                             "重新执行一键部署可断点续传。")
        try:
            chunk = channel.recv(65536) if channel.recv_ready() else b""
            err_chunk = (channel.recv_stderr(65536)
                         if channel.recv_stderr_ready() else b"")
        except socket.timeout:
            chunk, err_chunk = b"", b""
        data = chunk + err_chunk
        if data:
            buffer += data
            parts = re.split(rb"[\r\n]+", buffer)
            buffer = parts.pop() if parts else b""
            for part in parts:
                line = part.decode("utf-8", "replace").strip()
                if not line:
                    continue
                tail.append(line)
                tail = tail[-50:]
                now = time.monotonic()
                is_progress = "%" in line or "ETA" in line
                if line != last_line and (not is_progress
                                          or now - last_logged >= 2.0):
                    log(line[-200:])
                    last_logged = now
                    last_line = line
        if channel.exit_status_ready() and not channel.recv_ready() \
                and not channel.recv_stderr_ready():
            break
        if not data:
            time.sleep(0.2)
    if buffer.strip():
        tail.append(buffer.decode("utf-8", "replace").strip())
    return channel.recv_exit_status(), "\n".join(tail[-50:])


def test_ssh(**connect_kwargs) -> str:
    """Connect and run a trivial command; return a status line."""
    client = ssh_connect(**connect_kwargs)
    try:
        _code, out, _err = _run(client, "uname -a; python3 --version", timeout=20)
        return "SSH 连接成功: " + " / ".join(out.strip().splitlines())
    finally:
        client.close()


# ---------------------------------------------------------------------------
# Connection-failure helpers (pure, unit-tested)
# ---------------------------------------------------------------------------
# The cloud service only listens on the server's own 127.0.0.1:8765, so
# the client reaches it through an SSH tunnel that makes the *local*
# 127.0.0.1:<port> forward there.  Without the tunnel, connecting to
# local loopback is refused (WinError 10061 on Windows) — the raw OS
# error tells the user nothing, so the GUI translates it via these.
def is_loopback_host(host: object) -> bool:
    """True for localhost / 127.0.0.0/8 / ::1 (the tunnel endpoint)."""
    text = str(host or "").strip().strip("[]").rstrip(".").lower()
    if text in ("localhost", ""):
        return text == "localhost"
    try:
        return ipaddress.ip_address(text).is_loopback
    except ValueError:
        return False


def needs_tunnel(host: object, tunnel_active: bool) -> bool:
    """Loopback target + no tunnel => must establish the tunnel first."""
    return is_loopback_host(host) and not tunnel_active


def _exception_chain(exc: BaseException) -> Iterable[BaseException]:
    seen = set()
    current: Optional[BaseException] = exc
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        yield current
        current = current.__cause__ or current.__context__


def is_connection_refused(exc: BaseException) -> bool:
    """True for ECONNREFUSED / WinError 10061, incl. wrapped causes."""
    for err in _exception_chain(exc):
        if isinstance(err, ConnectionRefusedError):
            return True
        if getattr(err, "errno", None) in (errno.ECONNREFUSED, 10061):
            return True
        if getattr(err, "winerror", None) == 10061:
            return True
    text = str(exc)
    return "10061" in text or "Connection refused" in text \
        or "积极拒绝" in text


def friendly_connection_error(host: str, port: int, exc: BaseException,
                              tunnel_active: bool) -> str:
    """User-readable connection failure; never a bare WinError 10061."""
    detail = f"原始错误: {exc}"
    if is_loopback_host(host) and is_connection_refused(exc):
        if not tunnel_active:
            return (
                "连接被拒绝: SSH 隧道尚未建立。\n\n"
                "云端服务只监听服务器自己的 127.0.0.1:8765, 本机必须先建 "
                "SSH 隧道, 把本地 127.0.0.1 端口转发过去才能连接。"
                "点「一键建立隧道」即可 (测试连接/上传模型/开始变声也会"
                "自动建立)。\n\n" + detail)
        return (
            "连接被拒绝: SSH 隧道已建立, 但云端服务没有在监听。\n\n"
            "请到「云端」页点「刷新状态」确认服务在运行, 未运行则点"
            "「启动」或重新一键部署。\n\n" + detail)
    if is_connection_refused(exc):
        return (f"连接被拒绝: {host}:{port} 没有服务在监听, "
                f"或被防火墙拦截。\n\n" + detail)
    return f"无法连接 {host}:{port}。\n\n" + detail


def _fetch_token_on_client(client, install_dir: str) -> str:
    """Read <install_dir>/token.txt over SFTP. Never logs the token."""
    install_dir = _validate_install_dir(install_dir)
    sftp = client.open_sftp()
    try:
        with sftp.open(f"{install_dir}/token.txt", "r") as fh:
            token = fh.read().decode("utf-8", "replace").strip()
    except OSError as exc:
        raise CloudError(
            f"无法读取云端令牌 {install_dir}/token.txt "
            f"(服务可能尚未部署): {exc}") from exc
    finally:
        sftp.close()
    if not token:
        raise CloudError(f"云端令牌文件为空: {install_dir}/token.txt")
    return token


def fetch_token(install_dir: str = DEFAULT_INSTALL_DIR,
                **connect_kwargs) -> str:
    """Fetch the already-deployed service token over SSH.

    Lets an already-running deployment work without redeploying (the
    token is session-only in the client, so a fresh client start has
    an empty token field).  The token is returned to the caller only;
    it is never logged or printed here.
    """
    install_dir = _validate_install_dir(install_dir)
    client = ssh_connect(**connect_kwargs)
    try:
        return _fetch_token_on_client(client, install_dir)
    finally:
        client.close()


def _upload_tree(sftp, local_dir: Path, remote_dir: str, log: Callable[[str], None]) -> int:
    count = 0
    _sftp_makedirs(sftp, remote_dir)
    for path in sorted(local_dir.rglob("*")):
        if path.is_dir() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        rel = path.relative_to(local_dir).as_posix()
        remote = f"{remote_dir}/{rel}"
        _sftp_makedirs(sftp, remote.rsplit("/", 1)[0])
        sftp.put(str(path), remote)
        count += 1
        log(f"上传 {rel}")
    return count


def _sftp_makedirs(sftp, remote_dir: str) -> None:
    parts = [p for p in remote_dir.split("/") if p]
    current = "/" if remote_dir.startswith("/") else ""
    for part in parts:
        current = f"{current}{part}" if current in ("", "/") else f"{current}/{part}"
        try:
            sftp.stat(current)
        except OSError:
            sftp.mkdir(current)


_DANGEROUS_DIRS = {
    "/", "/root", "/home", "/usr", "/etc", "/var", "/opt", "/bin",
    "/sbin", "/lib", "/lib64", "/boot", "/dev", "/proc", "/sys", "/tmp",
}


def _validate_install_dir(install_dir: str) -> str:
    """Guard every remote path operation (especially ``rm -rf``).

    The install dir must be a specific absolute path at least two
    levels deep, with no ``..``/``~``/shell metacharacters.  This is
    checked locally before any SSH command is built, and
    :func:`build_delete_command` re-checks the resolved path remotely.
    """
    install_dir = (install_dir or DEFAULT_INSTALL_DIR).strip().rstrip("/")
    if not install_dir.startswith("/"):
        raise CloudError(f"安装目录不安全: {install_dir!r} (必须是绝对路径)")
    parts = [p for p in install_dir.split("/") if p]
    # System trees are off-limits at any depth (e.g. /usr/local).
    if parts and parts[0] in ("usr", "etc", "var", "bin", "sbin", "lib",
                              "lib64", "boot", "dev", "proc", "sys"):
        raise CloudError(f"安装目录不安全: {install_dir!r} (系统目录)")
    if install_dir in _DANGEROUS_DIRS or len(parts) < 2:
        raise CloudError(
            f"安装目录不安全: {install_dir!r} (必须是至少两级深的具体目录, "
            f"如 {DEFAULT_INSTALL_DIR})")
    if any(part in (".", "..") for part in parts):
        raise CloudError(f"安装目录不安全: {install_dir!r} (不能包含 . 或 ..)")
    if any(ch in install_dir for ch in ";&|`$\"'\\~<>\n\r\t"):
        raise CloudError(f"安装目录包含非法字符: {install_dir!r}")
    return install_dir


# ---------------------------------------------------------------------------
# RVC package root finder (pure, unit-tested)
# ---------------------------------------------------------------------------
# Marker -> score.  A real RVC tree (Retrieval-based-Voice-Conversion)
# has infer-web.py at its root plus configs/ assets/ tools/; the
# ModelScope .7z may nest that tree one or more levels deep (verified
# live: RVC20260723Nvidia/RVC20260718Nvidia/{infer,configs,assets,
# webui.py,realtime_gui.py,...} — the inner dir is the real root, and
# that fork has no infer-web.py, hence webui.py/realtime_gui.py).
_RVC_MARKERS = {
    "infer-web.py": 5,
    "webui.py": 5,
    "realtime_gui.py": 3,
    "configs": 2,
    "assets": 2,
    "infer": 2,
    "tools": 1,
    "requirements.txt": 1,
    "lib": 1,
}
# A single one of these is enough to qualify a directory as an RVC root.
_RVC_STRONG_MARKERS = {"infer-web.py", "webui.py", "realtime_gui.py"}


def find_rvc_root(paths: Iterable[str]) -> Optional[str]:
    """Find the real RVC root in a listing of file/dir paths.

    ``paths`` may be absolute or relative POSIX paths (files and/or
    directories, trailing slashes allowed).  Every directory that
    directly contains marker entries is scored; the highest score
    wins, ties break toward the shallower directory.  Returns the
    root as a POSIX path string, or ``None`` when no directory looks
    like an RVC tree (a strong marker — ``infer-web.py`` / ``webui.py``
    / ``realtime_gui.py`` — or at least two other markers are required,
    so a stray ``tools/`` folder does not qualify).
    """
    scores: Dict[str, int] = {}
    markers_seen: Dict[str, set] = {}
    for raw in paths:
        path = str(raw).strip().rstrip("/")
        if not path:
            continue
        pure = PurePosixPath(path)
        name = pure.name
        if name not in _RVC_MARKERS:
            continue
        parent = str(pure.parent)
        scores[parent] = scores.get(parent, 0) + _RVC_MARKERS[name]
        markers_seen.setdefault(parent, set()).add(name)
    candidates = [
        parent for parent, seen in markers_seen.items()
        if seen & _RVC_STRONG_MARKERS or len(seen) >= 2
    ]
    if not candidates:
        return None
    candidates.sort(key=lambda p: (-scores[p], p.count("/"), p))
    return candidates[0]


# ---------------------------------------------------------------------------
# requirements.txt filtering (pure, unit-tested)
# ---------------------------------------------------------------------------
_WINDOWS_ONLY_PACKAGES = {
    "pywin32", "pywinpty", "winsound", "win32api", "win32con",
    "pywin32-ctypes", "pypiwin32", "windows-curses",
}
# Provided by the AutoDL PyTorch 2.1.2 / CUDA 11.8 image; reinstalling
# from a Windows package's pins would likely break CUDA or take forever.
# NOTE: torchaudio is NOT in that image (verified live) and
# infer.rtrvc imports it, so it is deliberately not skipped here;
# _install_package_dependencies adds the matching cu118 build.
_IMAGE_PROVIDED_PACKAGES = {"torch", "torchvision"}
# GUI / WebUI / UVR-only packages in the ModelScope package's
# requirements: not needed for headless streaming inference on the
# cloud host, and several have no Python 3.10 Linux wheels.
_NOT_NEEDED_PACKAGES = {
    "gradio", "freesimplegui", "sounddevice", "opencv-python-headless",
    "opencv-python", "tensorboard", "pymss", "pymss-core",
    "onnxruntime-gpu", "onnxruntime", "nvidia-cudnn-cu11",
    "nvidia-cublas-cu11", "nvidia-cuda-runtime-cu11",
    "nvidia-cuda-nvrtc-cu11", "nvidia-cufft-cu11", "av",
    "ffmpeg-python", "matplotlib", "networkx", "altair", "fastapi",
    "uvicorn", "starlette", "websockets", "httpx", "pydantic",
    "anyio", "markdown-it-py", "local-attention",
}
# The verified ModelScope package ships requirments_cu118_py312.txt
# (sic) instead of requirements.txt.
_REQUIREMENTS_CANDIDATES = (
    "requirements.txt",
    "requirments_cu118_py312.txt",
    "requirements_cu118.txt",
    "requirments_cu128_py312.txt",
    "requirments_cpu_py312.txt",
)


def filter_requirements(text: str) -> Tuple[List[str], List[str]]:
    """Filter a package ``requirements.txt`` for Linux / Python 3.10.

    Returns ``(kept, skipped)`` where ``skipped`` entries carry the
    reason.  Windows-only packages, Windows platform markers, local
    paths / editable installs, and the torch stack (already in the
    server image) are skipped and reported instead of blindly
    installed.  Everything else is kept verbatim.
    """
    kept: List[str] = []
    skipped: List[str] = []
    for raw_line in str(text or "").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        requirement, _, marker = line.partition(";")
        requirement = requirement.strip()
        marker = marker.strip().lower()
        if "win32" in marker or "windows" in marker:
            skipped.append(f"{line}  # 跳过: Windows 平台标记")
            continue
        if requirement.startswith(("-", ".", "/", "~")) or "://" in requirement \
                or requirement.lower().startswith("file:"):
            skipped.append(f"{line}  # 跳过: 本地路径/选项/直链, 不自动安装")
            continue
        name_match = re.match(r"([A-Za-z0-9_.\-]+)", requirement)
        name = (name_match.group(1).lower().replace("_", "-")
                if name_match else "")
        if name in _WINDOWS_ONLY_PACKAGES:
            skipped.append(f"{line}  # 跳过: Windows 专用包")
            continue
        if name in _IMAGE_PROVIDED_PACKAGES:
            skipped.append(f"{line}  # 跳过: 镜像已提供 (PyTorch/CUDA), 不重装")
            continue
        if name in _NOT_NEEDED_PACKAGES:
            skipped.append(f"{line}  # 跳过: 云端流式推理不需要 (GUI/WebUI/UVR)")
            continue
        kept.append(line)
    return kept, skipped


# ---------------------------------------------------------------------------
# Remote command builders (pure, unit-tested for quoting/guards)
# ---------------------------------------------------------------------------
def build_download_command(install_dir: str, url: str, filename: str) -> str:
    """Resume-capable download of the ModelScope package ON THE SERVER.

    Prefers ``curl -C -`` (resume), falls back to ``wget -c``.  The
    archive lands in ``<install_dir>/packages/<filename>``.
    """
    install_dir = _validate_install_dir(install_dir)
    if "/" in filename or filename in ("", ".", ".."):
        raise CloudError(f"包文件名不合法: {filename!r}")
    packages_dir = f"{install_dir}/packages"
    archive = f"{packages_dir}/{filename}"
    q_dir, q_archive, q_url = (shlex.quote(packages_dir),
                               shlex.quote(archive), shlex.quote(url))
    return (
        f"mkdir -p {q_dir} && cd {q_dir} && "
        f"if command -v curl >/dev/null 2>&1; then "
        f"curl -L --fail --retry 5 --retry-delay 5 -C - "
        f"--progress-bar -o {q_archive} {q_url}; "
        f"elif command -v wget >/dev/null 2>&1; then "
        f"wget -c --tries=5 -O {q_archive} {q_url}; "
        f"else echo '服务器上没有 curl/wget, 无法下载魔塔包' >&2; exit 127; fi"
    )


def build_extract_command(install_dir: str, archive: str,
                          extract_dir: str) -> str:
    """Extract a .7z on the server.

    Order: existing ``7z``/``7zz`` -> existing ``py7zr`` -> pip-install
    ``py7zr`` (pure Python, no root/apt needed) -> ``apt-get install
    p7zip-full`` as a last resort.  All paths are shell-quoted.
    """
    install_dir = _validate_install_dir(install_dir)
    for path, what in ((archive, "压缩包路径"), (extract_dir, "解压目录")):
        if not path.startswith(install_dir + "/"):
            raise CloudError(f"{what}不在安装目录内: {path!r}")
    q_archive, q_extract = shlex.quote(archive), shlex.quote(extract_dir)
    # Skip the bundled Windows runtime/TEMP (38k files, useless on the
    # Linux cloud host; verified in the ModelScope package layout).
    py7zr_extract = (
        "python3 -c 'import py7zr,sys; "
        "z=py7zr.SevenZipFile(sys.argv[1]); "
        "t=[n for n in z.getnames() if \"/runtime/\" not in n "
        "and \"/TEMP/\" not in n and \"__pycache__\" not in n]; "
        "z.extract(sys.argv[2], targets=t)' "
        f"{q_archive} {q_extract}"
    )
    return (
        f"mkdir -p {q_extract} && "
        f"if command -v 7z >/dev/null 2>&1; then "
        f"7z x -y -xr!runtime -xr!TEMP -o{q_extract} {q_archive}; "
        f"elif command -v 7zz >/dev/null 2>&1; then "
        f"7zz x -y -xr!runtime -xr!TEMP -o{q_extract} {q_archive}; "
        f"elif python3 -c 'import py7zr' >/dev/null 2>&1; then "
        f"{py7zr_extract}; "
        f"elif python3 -m pip install --user py7zr; then "
        f"{py7zr_extract}; "
        f"elif command -v apt-get >/dev/null 2>&1; then "
        f"apt-get update && apt-get install -y p7zip-full && "
        f"7z x -y -xr!runtime -xr!TEMP -o{q_extract} {q_archive}; "
        f"else echo '无法解压 .7z: 无 7z/py7zr/apt' >&2; exit 127; fi"
    )


def build_list_tree_command(root: str) -> str:
    """List dirs/files (bounded) under ``root`` for :func:`find_rvc_root`."""
    if not root.startswith("/") or any(ch in root for ch in ";&|`$\"'\\\n"):
        raise CloudError(f"目录不合法: {root!r}")
    q = shlex.quote(root)
    return (f"find {q} -maxdepth 5 \\( -type d -o -type f \\) "
            f"-print 2>/dev/null | head -n 8000")


def build_delete_command(install_dir: str) -> str:
    """``rm -rf`` the install dir, re-guarded on the remote host.

    The resolved (symlink-free) path must not be a system directory
    and must be at least two levels deep; otherwise the command
    refuses and deletes nothing.
    """
    install_dir = _validate_install_dir(install_dir)
    q = shlex.quote(install_dir)
    dangerous = " ".join(sorted(_DANGEROUS_DIRS))
    return (
        f"target={q}; "
        f"resolved=$(readlink -f \"$target\" 2>/dev/null || echo \"$target\"); "
        f"case \" {dangerous} \" in *\" $resolved \"*) "
        f"echo \"拒绝删除系统目录: $resolved\" >&2; exit 3;; esac; "
        f"depth=$(printf %s \"$resolved\" | awk -F/ '{{print NF-1}}'); "
        f"if [ \"$depth\" -lt 2 ]; then "
        f"echo \"拒绝删除过浅的目录: $resolved\" >&2; exit 3; fi; "
        f"rm -rf -- \"$resolved\""
    )


def _detect_gpu_on_client(client) -> Tuple[str, str]:
    """Run nvidia-smi on an open SSH client -> (gpu_name, recommendation)."""
    code, out, _err = _run(
        client,
        "nvidia-smi --query-gpu=name --format=csv,noheader 2>/dev/null | head -n 1",
        timeout=30,
    )
    name = out.strip().splitlines()[0].strip() if code == 0 and out.strip() else ""
    return name, recommend_gpu_type(name)


def detect_gpu_remote(**connect_kwargs) -> Dict[str, str]:
    """SSH in, detect the GPU model, return name + recommended package."""
    client = ssh_connect(**connect_kwargs)
    try:
        name, recommended = _detect_gpu_on_client(client)
        return {"gpu_name": name, "recommended_gpu_type": recommended}
    finally:
        client.close()


def _remote_find_rvc_root(client, extract_dir: str) -> Optional[str]:
    code, out, _err = _run(client, build_list_tree_command(extract_dir),
                           timeout=120)
    if code != 0 or not out.strip():
        return None
    return find_rvc_root(out.splitlines())


def _download_and_extract_package(
    client, install_dir: str, package: Dict[str, str],
    log: Callable[[str], None],
) -> Optional[str]:
    """Download (on server) + extract the ModelScope .7z; return RVC root.

    Idempotent: if this package was already extracted and an RVC root
    is found, the download/extract is skipped.  If extraction fails
    over a pre-existing (possibly truncated) archive, the archive is
    deleted and downloaded once more from scratch.
    """
    filename = package["filename"]
    stem = filename[:-3] if filename.endswith(".7z") else filename
    archive = f"{install_dir}/packages/{filename}"
    extract_dir = f"{install_dir}/rvc-package/{stem}"

    existing_root = _remote_find_rvc_root(client, extract_dir)
    if existing_root:
        log(f"RVC 包已解压, 跳过下载: {existing_root}")
        return existing_root

    for attempt in (1, 2):
        log(f"在服务器上下载魔塔包 {filename} (断点续传, 包较大请耐心等待)…")
        code, tail = _run_streaming(
            client,
            build_download_command(install_dir, package["url"], filename),
            "下载魔塔包", log, timeout=7200,
        )
        if code != 0:
            # curl -C - on an already-complete file fails with a range
            # error; if the archive exists, let extraction judge it.
            _c, size_out, _e = _run(
                client, f"stat -c %s {shlex.quote(archive)} 2>/dev/null || echo 0",
                timeout=30)
            if not size_out.strip().isdigit() or int(size_out.strip()) == 0:
                raise CloudError(f"下载魔塔包失败 (退出码 {code}):\n{tail[-1500:]}")
            log("下载命令返回非零但压缩包已存在, 尝试直接解压…")
        log(f"解压 {filename} -> {extract_dir} …")
        code, tail = _run_streaming(
            client, build_extract_command(install_dir, archive, extract_dir),
            "解压魔塔包", log, timeout=3600,
        )
        root = _remote_find_rvc_root(client, extract_dir) if code == 0 else None
        if root:
            log(f"已定位 RVC 根目录: {root}")
            return root
        if attempt == 1:
            log("解压后未找到 RVC 根目录 (压缩包可能不完整), "
                "删除后重新下载一次…")
            _run(client, f"rm -f {shlex.quote(archive)}", timeout=60)
            continue
        raise CloudError(
            "解压完成但未找到 RVC 根目录 (缺少 infer-web.py / configs / "
            f"assets 等标记), 请检查 {extract_dir} 的内容。\n{tail[-1000:]}")
    return None  # unreachable


def _install_package_dependencies(
    client, install_dir: str, rvc_root: Optional[str],
    log: Callable[[str], None],
) -> str:
    """Best-effort install of the RVC package's requirements.

    Filtered for Linux/Python 3.10 (see :func:`filter_requirements`)
    and installed into the deploy venv (created with
    ``--system-site-packages`` so the image's PyTorch stays visible).
    Failure is reported, not fatal: the service still starts and the
    engine adapter surfaces the precise reason in READY/stats.
    """
    if not rvc_root:
        return "未定位 RVC 包, 仅安装服务端依赖 (numpy)"
    out = ""
    for candidate in _REQUIREMENTS_CANDIDATES:
        requirements_path = f"{rvc_root}/{candidate}"
        code, out, _err = _run(
            client, f"cat {shlex.quote(requirements_path)}", timeout=60)
        if code == 0 and out.strip():
            log(f"使用包内依赖文件: {candidate}")
            break
        out = ""
    if not out.strip():
        log("RVC 包内没有 requirements 文件, 仅安装服务端依赖 (numpy)")
        return "包内无 requirements 文件, 仅服务端依赖"
    kept, skipped = filter_requirements(out)
    for line in skipped:
        log(f"依赖过滤: {line}")
    if not any(line.lower().startswith("torchaudio") for line in kept):
        # infer.rtrvc imports torchaudio; the AutoDL image lacks it.
        kept = ["--extra-index-url https://download.pytorch.org/whl/cu118",
                "torchaudio==2.1.2+cu118"] + kept
    if not kept:
        return f"包内依赖全部被过滤 ({len(skipped)} 项), 仅服务端依赖"
    filtered_path = f"{install_dir}/requirements-rvc-filtered.txt"
    sftp = client.open_sftp()
    try:
        with sftp.open(filtered_path, "w") as fh:
            fh.write("\n".join(kept) + "\n")
    finally:
        sftp.close()
    log(f"安装 RVC 包依赖 ({len(kept)} 项, 已过滤 {len(skipped)} 项; "
        "首次可能需要较久)…")
    q = shlex.quote(install_dir)
    code, tail = _run_streaming(
        client,
        f"cd {q} && if [ -x .venv/bin/python ]; then "
        f".venv/bin/python -m pip install -r {shlex.quote(filtered_path)}; "
        f"else python3 -m pip install --user "
        f"-r {shlex.quote(filtered_path)}; fi",
        "安装 RVC 包依赖", log, timeout=3600,
    )
    if code != 0:
        log("警告: RVC 包依赖安装未完全成功, 服务仍会启动; "
            "真实推理可能不可用, 原因见 READY/stats 与部署日志。")
        return f"包依赖安装失败 (退出码 {code}), 服务以直通引擎启动"
    return f"包依赖安装完成 ({len(kept)} 项, 过滤 {len(skipped)} 项)"


def deploy_and_start(
    install_dir: str = DEFAULT_INSTALL_DIR,
    server_port: int = DEFAULT_SERVER_PORT,
    gpu_type: str = DEFAULT_GPU_TYPE,
    download_package: bool = True,
    auto_detect_gpu: bool = True,
    log: Callable[[str], None] = lambda _msg: None,
    **connect_kwargs,
) -> Dict[str, str]:
    """一键部署并启动云端.

    Flow: (optionally) detect GPU for a recommendation — the manual
    ``gpu_type`` selection always wins — upload server/+common/,
    download the selected ModelScope RVC package **on the server**
    (resume-capable), extract it, locate the real RVC root, install
    dependencies (server venv + filtered package requirements),
    generate a token on the server, start the service with
    ``RVC_PACKAGE_ROOT`` pointing at the located root.

    Returns token/host/port (for GUI autofill of the 变声 page) plus
    deployment details.  The token is never written to the log.
    """
    install_dir = _validate_install_dir(install_dir)
    gpu_type = normalize_gpu_type(gpu_type)
    package = package_for_gpu_type(gpu_type)
    client = ssh_connect(**connect_kwargs)
    try:
        log(f"已连接, 准备部署到 {install_dir}")
        _c, env_out, _e = _run(
            client, "python3 --version; uname -srm", timeout=30)
        if env_out.strip():
            log("云端环境: " + " / ".join(env_out.strip().splitlines()))

        gpu_name, recommended = "", gpu_type
        if auto_detect_gpu:
            gpu_name, recommended = _detect_gpu_on_client(client)
            if gpu_name:
                log(f"检测到显卡: {gpu_name} (推荐包类型: {recommended})")
                if recommended != gpu_type:
                    log(f"注意: 推荐与手动选择 ({gpu_type}) 不一致, "
                        "按手动选择部署。")
            else:
                log("未检测到显卡信息 (nvidia-smi 无输出), 按手动选择部署。")

        _run_checked(client, f"mkdir -p {shlex.quote(install_dir)}/models",
                     "创建目录")
        sftp = client.open_sftp()
        try:
            total = 0
            for pkg in ("server", "common"):
                total += _upload_tree(
                    sftp, SRC_ROOT / pkg, f"{install_dir}/src/{pkg}", log
                )
            for marker in (f"{install_dir}/src/server/__init__.py",
                           f"{install_dir}/src/common/__init__.py"):
                try:
                    sftp.stat(marker)
                except OSError:
                    with sftp.open(marker, "w") as fh:
                        fh.write("")
            log(f"共上传 {total} 个文件")
        finally:
            sftp.close()

        rvc_root: Optional[str] = None
        if download_package:
            log(f"显卡类型: {gpu_type}, 魔塔包: {package['filename']}")
            rvc_root = _download_and_extract_package(
                client, install_dir, package, log)
        else:
            log("跳过魔塔包下载 (download_package=False), 使用直通引擎")

        if rvc_root:
            # Expose the package's bundled voice models in models/ so
            # they appear in the client's model list immediately.
            _run(
                client,
                f"mkdir -p {shlex.quote(install_dir)}/models && "
                f"for f in {shlex.quote(rvc_root)}/assets/weights/*.pth "
                f"{shlex.quote(rvc_root)}/assets/indices/*.index; do "
                f"[ -e \"$f\" ] && ln -sf \"$f\" "
                f"{shlex.quote(install_dir)}/models/; done; "
                f"ls {shlex.quote(install_dir)}/models",
                timeout=60)
            log("已链接包内自带模型到 models/ (如有)")

        # Persist deployment metadata (no secrets) so later
        # start/restart/repair know where the RVC package lives.
        # deploy.sh sources rvc_env.sh if present.
        sftp = client.open_sftp()
        try:
            with sftp.open(f"{install_dir}/.rvc_package.json", "w") as fh:
                fh.write(json.dumps({
                    "gpu_type": gpu_type,
                    "package_url": package["url"],
                    "package_file": package["filename"],
                    "rvc_root": rvc_root,
                    "gpu_name": gpu_name,
                }, ensure_ascii=False, indent=2))
            with sftp.open(f"{install_dir}/rvc_env.sh", "w") as fh:
                if rvc_root:
                    fh.write("export RVC_PACKAGE_ROOT="
                             f"{shlex.quote(rvc_root)}\n")
                else:
                    fh.write("# no RVC package deployed\n")
        finally:
            sftp.close()

        # Generate the token ON THE SERVER and read it back over SFTP,
        # so it never appears in a remote command string / process list.
        q = shlex.quote(install_dir)
        _run_checked(
            client,
            "python3 -c 'import secrets; "
            "print(secrets.token_urlsafe(24))' "
            f"> {q}/token.txt && chmod 600 {q}/token.txt",
            "生成令牌",
        )
        sftp = client.open_sftp()
        try:
            with sftp.open(f"{install_dir}/token.txt", "r") as fh:
                token = fh.read().decode("utf-8", "replace").strip()
        finally:
            sftp.close()
        if not token:
            raise CloudError("令牌生成后读取为空, 请检查云端 token.txt")
        log("已生成新的服务令牌 (token.txt, 权限 600; 令牌不写入日志)")

        log("安装服务端依赖 (venv + numpy, 首次可能需要几分钟)…")
        _run_checked(
            client,
            f"cd {q} && INSTALL_DIR={q} PORT={int(server_port)} "
            "bash src/server/deploy.sh install",
            "安装依赖", timeout=900,
        )
        deps_status = _install_package_dependencies(
            client, install_dir, rvc_root, log)
        log(f"依赖状态: {deps_status}")

        log("启动服务…")
        out = _run_checked(
            client,
            f"cd {q} && INSTALL_DIR={q} PORT={int(server_port)} "
            "bash src/server/deploy.sh restart",
            "启动服务", timeout=120,
        )
        status = _run_checked(
            client,
            f"cd {q} && INSTALL_DIR={q} PORT={int(server_port)} "
            "bash src/server/deploy.sh status",
            "查询状态", timeout=60,
        )
        log(out.strip())
        log(status.strip())
        return {
            "token": token,
            "host": str(connect_kwargs.get("host", "")),
            "port": str(int(server_port)),
            "install_dir": install_dir,
            "status": status.strip(),
            "gpu_type": gpu_type,
            "gpu_name": gpu_name,
            "recommended_gpu_type": recommended,
            "package_url": package["url"],
            "package_file": package["filename"],
            "rvc_root": rvc_root or "",
            "deps_status": deps_status,
        }
    finally:
        client.close()


def service_action(
    action: str,
    install_dir: str = DEFAULT_INSTALL_DIR,
    server_port: int = DEFAULT_SERVER_PORT,
    **connect_kwargs,
) -> str:
    """start / stop / restart / status via deploy.sh on the remote host."""
    if action not in ("start", "stop", "restart", "status"):
        raise CloudError(f"未知服务操作: {action}")
    install_dir = _validate_install_dir(install_dir)
    client = ssh_connect(**connect_kwargs)
    try:
        q = shlex.quote(install_dir)
        return _run_checked(
            client,
            f"cd {q} && INSTALL_DIR={q} PORT={int(server_port)} "
            f"bash src/server/deploy.sh {action}",
            f"服务{action}", timeout=180,
        ).strip()
    finally:
        client.close()


def repair_environment(
    install_dir: str = DEFAULT_INSTALL_DIR,
    log: Callable[[str], None] = lambda _msg: None,
    **connect_kwargs,
) -> str:
    """环境修复: recreate venv/deps, ensure dirs + token, restart.

    The downloaded RVC package under ``rvc-package/`` is kept; only
    the venv is rebuilt (with ``--system-site-packages`` so the image
    PyTorch remains visible to the engine adapter).
    """
    install_dir = _validate_install_dir(install_dir)
    client = ssh_connect(**connect_kwargs)
    try:
        q = shlex.quote(install_dir)
        _c, marker, _e = _run(client, f"cat {q}/.rvc_package.json 2>/dev/null",
                              timeout=30)
        if marker.strip():
            log(f"已部署的 RVC 包信息: {marker.strip()[:300]}")
        log("清理旧 venv 并重新安装依赖 (保留已下载的 RVC 包)…")
        _run_checked(client, f"rm -rf {q}/.venv && mkdir -p {q}/models", "清理环境")
        out = _run_checked(
            client,
            f"cd {q} && INSTALL_DIR={q} bash src/server/deploy.sh install",
            "重装依赖", timeout=900,
        )
        log(out.strip())
        return _restart(client, install_dir)
    finally:
        client.close()


def _restart(client, install_dir: str) -> str:
    q = shlex.quote(install_dir)
    return _run_checked(
        client,
        f"cd {q} && INSTALL_DIR={q} bash src/server/deploy.sh restart",
        "重启服务", timeout=180,
    ).strip()


def download_log(
    local_path,
    install_dir: str = DEFAULT_INSTALL_DIR,
    **connect_kwargs,
) -> str:
    install_dir = _validate_install_dir(install_dir)
    client = ssh_connect(**connect_kwargs)
    try:
        sftp = client.open_sftp()
        try:
            sftp.get(f"{install_dir}/server.log", str(local_path))
        except OSError as exc:
            raise CloudError(f"下载日志失败 (云端可能还没有日志): {exc}") from exc
        finally:
            sftp.close()
        return str(local_path)
    finally:
        client.close()


def delete_deployment(
    install_dir: str = DEFAULT_INSTALL_DIR,
    **connect_kwargs,
) -> str:
    """停止服务并清空安装目录. Caller must confirm with the user first.

    Only the validated install dir is removed: the path is checked
    locally (:func:`_validate_install_dir`) and again remotely on the
    resolved path (:func:`build_delete_command`), so nothing outside
    the install dir can be wiped.
    """
    install_dir = _validate_install_dir(install_dir)
    client = ssh_connect(**connect_kwargs)
    try:
        q = shlex.quote(install_dir)
        _run(client, f"cd {q} && INSTALL_DIR={q} bash src/server/deploy.sh stop",
             timeout=60)
        _run_checked(client, build_delete_command(install_dir),
                     "删除部署目录", timeout=600)
        return f"已停止服务并删除 {install_dir}"
    finally:
        client.close()


class SSHTunnel:
    """Local port forward: 127.0.0.1:local_port -> remote 127.0.0.1:remote_port."""

    def __init__(self, local_port: int, remote_port: int = DEFAULT_SERVER_PORT,
                 **connect_kwargs):
        self.local_port = int(local_port)
        self.remote_port = int(remote_port)
        self._connect_kwargs = connect_kwargs
        self._client = None
        self._listener: Optional[socket.socket] = None
        self._thread: Optional[threading.Thread] = None
        self._stopped = threading.Event()

    @property
    def active(self) -> bool:
        return self._listener is not None and not self._stopped.is_set()

    def start(self) -> str:
        _require_paramiko()
        if self.active:
            return self.describe()
        self._client = ssh_connect(**self._connect_kwargs)
        listener = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        listener.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            listener.bind(("127.0.0.1", self.local_port))
            listener.listen(16)
            listener.settimeout(1.0)
        except OSError as exc:
            self._client.close()
            self._client = None
            raise CloudError(f"本地端口 {self.local_port} 无法监听: {exc}") from exc
        self._listener = listener
        self._stopped.clear()
        self._thread = threading.Thread(target=self._accept_loop, daemon=True,
                                        name="rvc-ssh-tunnel")
        self._thread.start()
        return self.describe()

    def describe(self) -> str:
        host = self._connect_kwargs.get("host", "?")
        return (f"隧道已建立: 127.0.0.1:{self.local_port} -> "
                f"{host} 的 127.0.0.1:{self.remote_port}")

    def stop(self) -> None:
        self._stopped.set()
        if self._listener is not None:
            try:
                self._listener.close()
            except OSError:
                pass
            self._listener = None
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def _accept_loop(self) -> None:
        while not self._stopped.is_set() and self._listener is not None:
            try:
                local_sock, _addr = self._listener.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            threading.Thread(target=self._forward, args=(local_sock,),
                             daemon=True).start()

    def _forward(self, local_sock: socket.socket) -> None:
        try:
            transport = self._client.get_transport()
            channel = transport.open_channel(
                "direct-tcpip",
                ("127.0.0.1", self.remote_port),
                local_sock.getpeername(),
            )
        except Exception:
            local_sock.close()
            return
        if channel is None:
            local_sock.close()
            return

        def pump(src, dst):
            try:
                while True:
                    data = src.recv(65536)
                    if not data:
                        break
                    dst.sendall(data)
            except (OSError, EOFError):
                pass
            finally:
                for sock in (src, dst):
                    try:
                        sock.close()
                    except Exception:
                        pass

        threading.Thread(target=pump, args=(local_sock, channel), daemon=True).start()
        threading.Thread(target=pump, args=(channel, local_sock), daemon=True).start()


def autodl_balance(token: str, endpoint: str = "") -> str:
    """AutoDL 余额查询.

    No endpoint is invented here: AutoDL does not publish a stable
    public balance API for this rebuild to target, so unless the user
    configures an endpoint that accepts ``Authorization: Bearer
    <token>`` and returns JSON, this reports that clearly instead of
    fabricating a number.
    """
    if not token:
        raise CloudError("请先填写 AutoDL Token (仅保存在本次会话内存中)")
    if not endpoint:
        raise CloudError(
            "未配置余额查询接口: 本重构版不内置/臆造 AutoDL API 地址。"
            "如你有可用的接口地址, 填入「余额接口 (可选)」后再查询; "
            "否则请在 AutoDL 控制台查看余额。"
        )
    import json
    import urllib.request

    request = urllib.request.Request(
        endpoint, headers={"Authorization": f"Bearer {token}",
                           "Accept": "application/json"}
    )
    try:
        with urllib.request.urlopen(request, timeout=15) as response:
            payload = response.read().decode("utf-8", "replace")
    except OSError as exc:
        raise CloudError(f"余额查询失败: {exc}") from exc
    try:
        data = json.loads(payload)
    except json.JSONDecodeError:
        return payload[:500]
    for key in ("balance", "amount", "money", "credit"):
        if isinstance(data, dict) and key in data:
            return f"余额: {data[key]}"
    return json.dumps(data, ensure_ascii=False)[:500]

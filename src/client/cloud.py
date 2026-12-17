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

# AutoDL preset default only.  Core deploy logic never assumes this
# path: every entry point takes the remote work directory from the
# GUI field (preset-prefilled, user-editable) as a required argument.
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
    "/resolve/master/RVC20260718NvidiaEA.7z"
)
MODELSCOPE_PACKAGE_URL_50 = (
    "https://www.modelscope.cn/models/TTJX03/rvc-windows-packages"
    "/resolve/master/RVC20260718Nvidia50x0EA.7z"
)
MODELSCOPE_PACKAGES: Dict[str, Dict[str, str]] = {
    GPU_TYPE_NORMAL: {
        "gpu_type": GPU_TYPE_NORMAL,
        "url": MODELSCOPE_PACKAGE_URL_NORMAL,
        "filename": "RVC20260718NvidiaEA.7z",
    },
    GPU_TYPE_50: {
        "gpu_type": GPU_TYPE_50,
        "url": MODELSCOPE_PACKAGE_URL_50,
        "filename": "RVC20260718Nvidia50x0EA.7z",
    },
}


# Prebuilt environment pack: tarball of a verified .venv (282.7 MB
# for py3.10/cu118, includes av + ffmpeg) so a fresh deploy skips
# the pip phase entirely.  Only the normal-Nvidia (cu118) pack
# exists so far; the 50-series image (cu128/py312) needs its own
# pack, so its default is empty (= pip).  The expected SHA256 is
# checked after download: on 2026-12-17 ModelScope still served the
# previous pack without av, which silently cost a ~2 min pip补装.
ENV_PACK_URL_NORMAL = (
    "https://www.modelscope.cn/models/TTJX03/rvc-windows-packages"
    "/resolve/master/rvc-env-py310-cu118.tar.gz"
)
ENV_PACK_FILENAME_NORMAL = "rvc-env-py310-cu118.tar.gz"
ENV_PACK_SHA256_NORMAL = (
    "56ae08e4f7551a28045b92dcc212c7d33c71ee3b712686474f3548775e97fdda"
)

# Defaults shipped by earlier builds.  A saved config holding one of
# these is NOT a user edit: the EA packages were re-uploaded as .7z
# and the old .zip links now 404 (live 2026-12-16), so they migrate
# to the current GPU-type default on load / preset switch.
LEGACY_PACKAGE_URLS = frozenset({
    "https://www.modelscope.cn/models/TTJX03/rvc-windows-packages"
    "/resolve/master/RVC20260718NvidiaEA.zip",
    "https://www.modelscope.cn/models/TTJX03/rvc-windows-packages"
    "/resolve/master/RVC20260718Nvidia50x0EA.zip",
})
# Env pack shipped with its current URL from the start; no legacy
# defaults yet.  Kept symmetric so future renames migrate the same way.
LEGACY_ENV_PACK_URLS = frozenset()
_KNOWN_PACKAGE_DEFAULTS = LEGACY_PACKAGE_URLS | frozenset(
    pkg["url"] for pkg in MODELSCOPE_PACKAGES.values())
_KNOWN_ENV_PACK_DEFAULTS = LEGACY_ENV_PACK_URLS | {ENV_PACK_URL_NORMAL}


def migrate_package_url(saved: object,
                        gpu_type: object = DEFAULT_GPU_TYPE) -> str:
    """Resolve a saved package URL against current defaults.

    Empty or any known default (legacy .zip or current .7z, either
    GPU type) -> current default for ``gpu_type``.  A genuinely
    custom saved link is respected verbatim (internal only; the
    link fields are no longer shown in the UI).
    """
    text = str(saved or "").strip()
    if not text or text in _KNOWN_PACKAGE_DEFAULTS:
        return package_for_gpu_type(gpu_type)["url"]
    return text


def package_url_is_custom(saved: object) -> bool:
    text = str(saved or "").strip()
    return bool(text) and text not in _KNOWN_PACKAGE_DEFAULTS


def migrate_env_pack_url(saved: object,
                         gpu_type: object = DEFAULT_GPU_TYPE) -> str:
    """Resolve a saved env-pack URL (None = never saved).

    None or any known default -> current default for ``gpu_type``
    (50-series: "").  A saved "" is a deliberate opt-out (pip path)
    and a custom link is respected; both survive migration.
    """
    if saved is None:
        return env_pack_url_for_gpu_type(gpu_type)
    text = str(saved or "").strip()
    if text in _KNOWN_ENV_PACK_DEFAULTS:
        return env_pack_url_for_gpu_type(gpu_type)
    return text


def env_pack_url_is_custom(saved: object) -> bool:
    if saved is None:
        return False
    return str(saved or "").strip() not in _KNOWN_ENV_PACK_DEFAULTS


def env_pack_url_for_gpu_type(gpu_type: object) -> str:
    """Default env-pack URL for a GPU type ("" = none ready, use pip)."""
    if normalize_gpu_type(gpu_type) == GPU_TYPE_50:
        return ""
    return ENV_PACK_URL_NORMAL


def env_pack_from_url(url: object) -> Optional[Dict[str, str]]:
    """Env-pack dict for a user URL; empty -> None (pip install path).

    Only http(s) .tar.gz/.tgz direct links are accepted, matching the
    guarded tar extraction in :func:`build_env_pack_extract_command`.
    """
    text = str(url or "").strip()
    if not text:
        return None
    from urllib.parse import unquote, urlparse
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CloudError(f"环境包下载链接不合法 (需 http/https 直链): {text!r}")
    filename = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    if not filename or "/" in filename or filename in (".", ".."):
        raise CloudError(f"无法从环境包链接识别文件名: {text!r}")
    if not filename.lower().endswith((".tar.gz", ".tgz")):
        raise CloudError(
            f"环境包只支持 .tar.gz/.tgz, 链接文件名: {filename!r}")
    return {"url": text, "filename": filename}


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


def package_from_url(url: object, gpu_type: object = DEFAULT_GPU_TYPE) -> Dict[str, str]:
    """Package dict for a user-edited download URL (user edit wins).

    Empty URL falls back to the GPU-type ModelScope default.  The
    filename is derived from the URL path (never hardcoded); only
    http(s) .zip/.7z archives are accepted, matching the extractor.
    """
    text = str(url or "").strip()
    if not text:
        return package_for_gpu_type(gpu_type)
    from urllib.parse import unquote, urlparse
    parsed = urlparse(text)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        raise CloudError(f"RVC 包下载链接不合法 (需 http/https 直链): {text!r}")
    filename = unquote(parsed.path.rstrip("/").rsplit("/", 1)[-1])
    if not filename or "/" in filename or filename in (".", ".."):
        raise CloudError(f"无法从下载链接识别包文件名: {text!r}")
    if not filename.lower().endswith((".zip", ".7z")):
        raise CloudError(
            f"RVC 包只支持 .zip/.7z 压缩包, 链接文件名: {filename!r}")
    return {"gpu_type": normalize_gpu_type(gpu_type),
            "url": text, "filename": filename}


# ---------------------------------------------------------------------------
# Cloud provider presets (云端页预设栏; pure, unit-tested)
# ---------------------------------------------------------------------------
# Presets ONLY prefill hints/defaults.  Core deploy logic is generic:
# it reads host/port/user/password/work-dir from the GUI fields and
# the internal package/env-pack URLs (not shown in the UI) whatever
# preset (if any) prefilled them.
PRESET_AUTODL = "AutoDL"
PRESET_YOUYUN = "优云智算"
PRESET_CUSTOM = "自定义配置"
CLOUD_PRESETS = [PRESET_AUTODL, PRESET_YOUYUN, PRESET_CUSTOM]
DEFAULT_CLOUD_PRESET = PRESET_AUTODL

RECOMMENDED_IMAGE_HINT = (
    "推荐镜像: PyTorch 2.1.2 / Python 3.10 / Ubuntu 22.04 / CUDA 11.8")

_CLOUD_PRESET_DEFS: Dict[str, Dict[str, str]] = {
    PRESET_AUTODL: {
        "ssh_hint": (
            "AutoDL SSH 格式: ssh -p <端口> root@connect.<区域>.seetacloud.com"
            " (以控制台「SSH 登录指令」为准, 粘贴到「登录指令」可自动识别; "
            "密码在控制台查看后手动填写)"),
        "image_hint": RECOMMENDED_IMAGE_HINT + " (AutoDL 选 PyTorch 2.1.2 镜像)",
        "cloud_user": "root",
        "cloud_install_dir": DEFAULT_INSTALL_DIR,
    },
    PRESET_YOUYUN: {
        "ssh_hint": (
            "优云智算 SSH 格式: ssh -p <端口> root@<控制台给出的 SSH 地址>"
            " (以优云智算控制台显示的登录指令为准, 粘贴到「登录指令」可自动识别; "
            "密码在控制台查看后手动填写, 请核对地址/端口/用户名)"),
        "image_hint": RECOMMENDED_IMAGE_HINT + " (优云智算优先选带 PyTorch 2.1.2 的镜像)",
        "cloud_user": "root",
        # Sensible generic default; user must verify against the
        # instance's actual writable/data disk before deploying.
        "cloud_install_dir": "/root/rvc-cloud",
    },
    PRESET_CUSTOM: {
        "ssh_hint": (
            "自定义配置: 字段全部手动填写 (已填的 SSH 信息会保留, "
            "切换预设不会清空)。填好 SSH 地址/端口/用户名/密码后, "
            "可点「测试连接并探测目录」自动探测远程可写目录。"),
        "image_hint": RECOMMENDED_IMAGE_HINT,
        "cloud_user": "",
        "cloud_install_dir": "",
    },
}


def normalize_cloud_preset(value: object) -> str:
    """Canonicalise a preset value; unknown -> AutoDL (first preset)."""
    text = str(value or "").strip()
    return text if text in CLOUD_PRESETS else DEFAULT_CLOUD_PRESET


def preset_defaults(preset: object,
                    gpu_type: object = DEFAULT_GPU_TYPE) -> Dict[str, str]:
    """Default hint/prefill values for a preset (pure).

    These are defaults only: the GUI merges them into the current
    fields with :func:`apply_preset_to_fields`, which preserves
    anything the user already entered (build-21 cleared SSH info
    on preset switch and users lost their connection fields).
    """
    name = normalize_cloud_preset(preset)
    definition = _CLOUD_PRESET_DEFS[name]
    if name == PRESET_CUSTOM:
        return {
            "preset": name, "ssh_hint": definition["ssh_hint"],
            "image_hint": definition["image_hint"],
            "cloud_host": "", "cloud_port": "", "cloud_user": "",
            "cloud_password": "", "cloud_install_dir": "",
            # Link fields are internal (not shown in UI): custom
            # preset still deploys with GPU-type defaults.
            "cloud_package_url": package_for_gpu_type(gpu_type)["url"],
            "cloud_env_pack_url": env_pack_url_for_gpu_type(gpu_type),
        }
    return {
        "preset": name, "ssh_hint": definition["ssh_hint"],
        "image_hint": definition["image_hint"],
        "cloud_host": "", "cloud_port": "", 
        "cloud_user": definition["cloud_user"],
        "cloud_password": "",
        "cloud_install_dir": definition["cloud_install_dir"],
        "cloud_package_url": package_for_gpu_type(gpu_type)["url"],
        # 50-series env pack is not ready yet: empty = pip path.
        "cloud_env_pack_url": env_pack_url_for_gpu_type(gpu_type),
    }


# Connection fields a preset switch must never clear: they belong to
# the user's instance, not to the provider preset.
PRESET_PRESERVED_FIELDS = (
    "cloud_host", "cloud_port", "cloud_user", "cloud_password",
    "cloud_key_path", "ssh_command",
)


def apply_preset_to_fields(current: Dict[str, str], preset: object,
                           gpu_type: object = DEFAULT_GPU_TYPE,
                           previous_preset: object = None,
                           package_url_edited: bool = False,
                           env_pack_url_edited: bool = False,
                           ) -> Dict[str, str]:
    """Merge a preset into current cloud fields (pure, unit-tested).

    Presets only change the hint text and prefill defaults:

    - SSH host/port/username/password/login command/private key the
      user entered are preserved verbatim for every preset, including
      自定义配置.  An empty username is prefilled from the preset.
    - Remote work directory follows the new preset default only when
      it is empty or still equals the previous preset's default; a
      manually edited directory is preserved.
    - Package URL follows the new preset/GPU default unless it is a
      genuinely custom link; known defaults (incl. legacy .zip
      links from older builds) always migrate to the current .7z
      default, even if a stale edited flag says otherwise.
    - Env-pack URL likewise; a manually cleared value (edited,
      empty) stays empty — the pip opt-out.
    """
    defaults = preset_defaults(preset, gpu_type)
    merged = dict(defaults)
    for key in PRESET_PRESERVED_FIELDS:
        value = str(current.get(key, "") or "")
        if value:
            merged[key] = value
        elif key not in merged:
            merged[key] = ""
    # Username: preserved when entered, else preset prefill (root).
    if not str(current.get("cloud_user", "") or ""):
        merged["cloud_user"] = defaults["cloud_user"]

    current_dir = str(current.get("cloud_install_dir", "") or "")
    previous_defaults = {
        preset_defaults(name, gpu_type)["cloud_install_dir"]
        for name in CLOUD_PRESETS
    }
    if previous_preset is not None:
        previous_dir = preset_defaults(
            previous_preset, gpu_type)["cloud_install_dir"]
        dir_is_default = current_dir in ("", previous_dir)
    else:
        dir_is_default = current_dir in previous_defaults
    merged["cloud_install_dir"] = (
        defaults["cloud_install_dir"] if dir_is_default else current_dir)

    current_url = str(current.get("cloud_package_url", "") or "")
    if package_url_edited and package_url_is_custom(current_url):
        merged["cloud_package_url"] = current_url
    current_env = current.get("cloud_env_pack_url", "")
    if env_pack_url_edited and env_pack_url_is_custom(current_env):
        merged["cloud_env_pack_url"] = str(current_env or "")
    return merged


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
    _tune_transport(client)
    return client


def _tune_transport(client) -> None:
    """Best-effort low-latency tuning of an established SSH transport.

    Real-device evidence (2026-12-16): during gaming the tunnel RTT
    spiked 37 ms -> 650/1057 ms and the playback buffer drained,
    cutting speech, while server inference stayed ~21 ms.  Nagle
    batching on the tunnel socket adds avoidable delay to small
    audio frames, and a silent transport can stall unnoticed, so:
    TCP_NODELAY on the underlying socket + 15 s SSH keepalive.
    Cipher preference is deliberately NOT forced: paramiko's
    SSHClient offers no pre-connect hook for security options
    (they must be set before Transport.start_client), and
    hand-rolling transport+auth to set them risks breaking host
    key / agent / key-file auth for a marginal gain.  All guarded:
    tuning must never break a working connection.
    """
    try:
        transport = client.get_transport()
    except Exception:
        return
    if transport is None:
        return
    try:
        transport.set_keepalive(15)
    except Exception:
        pass
    sock = getattr(transport, "sock", None)
    if sock is not None:
        try:
            sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (OSError, AttributeError):
            pass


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
# Remote writable-directory probe (自定义配置; pure logic unit-tested)
# ---------------------------------------------------------------------------
def probe_candidates(user: object = "root") -> List[str]:
    """Writable-dir probe priority list for ``user`` (spec order)."""
    match = re.match(r"[A-Za-z0-9_.-]+", str(user or "").strip())
    name = match.group(0) if match else "root"
    candidates = ["/root/autodl-tmp", "/root", f"/home/{name}",
                  "/workspace", "/data"]
    seen: List[str] = []
    for cand in candidates:
        if cand not in seen:
            seen.append(cand)
    return seen


def build_probe_command(user: object = "root") -> str:
    """Remote command printing ``WRITABLE <dir>`` per writable candidate."""
    quoted = " ".join(shlex.quote(c) for c in probe_candidates(user))
    return (f"for d in {quoted}; do "
            'if [ -d "$d" ] && [ -w "$d" ]; then '
            'echo "WRITABLE $d"; fi; done')


def parse_probe_output(output: object,
                       user: object = "root") -> Optional[str]:
    """First writable candidate (priority order) -> work directory.

    Parses ``WRITABLE <dir>`` lines from :func:`build_probe_command`;
    priority order wins over output order.  The returned work
    directory appends ``/rvc-cloud`` to the base (unless already
    there).  ``None`` when nothing writable was reported.
    """
    writable = set()
    for line in str(output or "").splitlines():
        line = line.strip()
        if line.startswith("WRITABLE "):
            writable.add(line[len("WRITABLE "):].strip().rstrip("/"))
    for cand in probe_candidates(user):
        if cand in writable:
            return cand if cand.endswith("/rvc-cloud") else cand + "/rvc-cloud"
    return None


def probe_remote_work_dir(**connect_kwargs) -> Dict[str, str]:
    """SSH in, probe writable dirs, return the suggested work directory.

    Raises :class:`CloudError` (prompting manual entry) when the
    connection works but no candidate directory is writable.
    """
    user = str(connect_kwargs.get("user") or "root")
    client = ssh_connect(**connect_kwargs)
    try:
        _code, out, _err = _run(client, build_probe_command(user), timeout=30)
    finally:
        client.close()
    work_dir = parse_probe_output(out, user)
    if not work_dir:
        raise CloudError(
            "连接成功, 但未探测到可写目录 (已试: "
            + ", ".join(probe_candidates(user))
            + ")。请手动填写「远程工作目录」。")
    return {"install_dir": work_dir,
            "base_dir": work_dir[: -len("/rvc-cloud")],
            "message": f"连接成功, 已探测到可写目录, 远程工作目录填入: {work_dir}"}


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


def fetch_token(install_dir: str,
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


# ---------------------------------------------------------------------------
# 咬字干声 (articulation pad) upload
# ---------------------------------------------------------------------------
# The pad is recorded on the LOCAL mic (cloud mic latency would eat
# into the ~5 s) and uploaded over SSH to
# <RVC root>/rvc_articulation/articulation_pad.wav, where the server
# adapter reads it when CONFIG articulation_enabled is on.  The RVC
# root comes from the deployment record (.rvc_package.json rvc_root);
# older deployments without that record fall back to scanning
# <install_dir>/rvc-package with find_rvc_root.
ARTICULATION_PAD_REMOTE_NAME = "articulation_pad.wav"


def articulation_remote_path(rvc_root: str) -> str:
    """Remote pad path for a resolved RVC root (pure, unit-tested)."""
    root = str(rvc_root or "").strip().rstrip("/")
    if not root.startswith("/") or ".." in root.split("/"):
        raise CloudError(f"RVC 根目录不合法: {rvc_root!r}")
    return f"{root}/rvc_articulation/{ARTICULATION_PAD_REMOTE_NAME}"


def parse_rvc_root_from_package_json(text: str) -> Optional[str]:
    """Extract rvc_root from .rvc_package.json content (pure)."""
    try:
        data = json.loads(text or "")
    except (ValueError, TypeError):
        return None
    if not isinstance(data, dict):
        return None
    root = str(data.get("rvc_root") or "").strip().rstrip("/")
    if root.startswith("/") and ".." not in root.split("/"):
        return root
    return None


def _resolve_rvc_root_on_client(client, install_dir: str) -> str:
    sftp = client.open_sftp()
    try:
        try:
            with sftp.open(f"{install_dir}/.rvc_package.json", "r") as fh:
                root = parse_rvc_root_from_package_json(
                    fh.read().decode("utf-8", "replace"))
        except OSError:
            root = None
    finally:
        sftp.close()
    if root:
        return root
    # Fallback: scan the extracted package tree for the real root.
    code, out, _err = _run(
        client,
        f"find {shlex.quote(install_dir + '/rvc-package')} -maxdepth 5 "
        r"\( -name infer -o -name configs -o -name realtime_gui.py "
        r"-o -name webui.py \) 2>/dev/null",
        timeout=60.0)
    root = find_rvc_root(out.splitlines()) if code == 0 else None
    if not root:
        raise CloudError(
            "未找到云端 RVC 根目录 (部署记录缺失且扫描无结果), "
            "请先一键部署后再录制干声")
    return root


def upload_articulation_pad(local_path, install_dir: str,
                            **connect_kwargs) -> str:
    """Upload the locally recorded dry voice to the cloud RVC root.

    Returns the remote path.  Creates rvc_articulation/ if missing.
    """
    install_dir = _validate_install_dir(install_dir)
    local = Path(local_path)
    if not local.is_file() or local.stat().st_size == 0:
        raise CloudError(f"本地干声文件不存在或为空: {local}")
    client = ssh_connect(**connect_kwargs)
    try:
        rvc_root = _resolve_rvc_root_on_client(client, install_dir)
        remote = articulation_remote_path(rvc_root)
        sftp = client.open_sftp()
        try:
            _sftp_makedirs(sftp, remote.rsplit("/", 1)[0])
            sftp.put(str(local), remote)
        finally:
            sftp.close()
        return remote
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
        if path.suffix in (".sh", ".py"):
            # Windows checkouts/builds may carry CRLF; bash rejects
            # `set -o pipefail\r` (live failure 2026-12-16).  Upload
            # text sources with LF endings always.
            data = path.read_bytes().replace(b"\r\n", b"\n")
            with sftp.open(remote, "wb") as fh:
                fh.write(data)
        else:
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
    install_dir = str(install_dir or "").strip().rstrip("/")
    if not install_dir:
        raise CloudError(
            "请填写远程工作目录 (选预设会自动预填, 自定义配置可点"
            "「测试连接并探测目录」自动探测, 也可手动填写)")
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
            f"如 /root/rvc-cloud)")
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
# ModelScope package may nest that tree one or more levels deep (verified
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

    Primary feature (spec): a directory containing both ``infer``
    and ``configs``, or containing ``infer/modules``.  This covers
    both layouts without hardcoding names: the EA .zip extracts
    directly to the root (``<extract>/infer`` + ``<extract>/configs``
    -> ``<extract>``), while the old .7z nests it
    (``<extract>/RVC20260723Nvidia/RVC20260718Nvidia/infer`` + ...
    -> the innermost matching directory).  Among feature matches
    the deepest wins.

    Fallback (older/partial trees): marker scoring — a strong marker
    (``infer-web.py`` / ``webui.py`` / ``realtime_gui.py``) or at
    least two other markers directly inside a directory; highest
    score wins, ties break toward the deeper directory.  Returns
    ``None`` when nothing looks like an RVC tree.
    """
    entries = []
    for raw in paths:
        path = str(raw).strip().rstrip("/")
        if path:
            entries.append(path)

    # --- primary: infer+configs / infer/modules feature ---
    infer_parents = set()    # dirs directly containing infer/
    configs_parents = set()  # dirs directly containing configs/
    modules_roots = set()    # dirs containing infer/modules
    for path in entries:
        parts = [seg for seg in path.split("/") if seg not in ("", ".")]
        prefix = "/" if path.startswith("/") else ""
        for idx, seg in enumerate(parts):
            parent = prefix + "/".join(parts[:idx]) or ("/" if prefix else ".")
            if seg == "infer":
                infer_parents.add(parent)
                if idx + 1 < len(parts) and parts[idx + 1] == "modules":
                    modules_roots.add(parent)
            elif seg == "configs":
                configs_parents.add(parent)
    feature = (infer_parents & configs_parents) | modules_roots
    if feature:
        return sorted(feature, key=lambda p: (-p.count("/"), p))[0]

    # --- fallback: marker scoring ---
    scores: Dict[str, int] = {}
    markers_seen: Dict[str, set] = {}
    for path in entries:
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
    candidates.sort(key=lambda p: (-scores[p], -p.count("/"), p))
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
    "anyio", "markdown-it-py",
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
# RVC dependency verification (pure helpers, unit-tested)
# ---------------------------------------------------------------------------
# Modules infer.rtrvc (and its import chain) needs at pipeline load.
# If any is missing the engine silently falls back to passthrough
# pitch-shift — the 2026-12-15 incident — so deploy/repair verify
# these imports in the venv python and report loudly instead.
REQUIRED_RVC_MODULES = (
    "faiss", "soundfile", "librosa", "transformers", "parselmouth",
    "torchaudio", "scipy", "torchfcpe", "ffmpeg", "av",
)
# Verified live on the AutoDL PyTorch 2.1.2+cu118 / Python 3.10 image.
# The package's own requirments_cu118_py312.txt targets Python 3.12 /
# torch 2.7; filtering it for py3.10 yields pins pip cannot install,
# and one bad pin fails the whole pip transaction (nothing gets
# installed).  On the verified image we therefore install this pinned
# minimal set; the filtered package requirements are the fallback for
# other images (and vice versa if the first attempt fails).
# torchaudio+cu118 comes from the Aliyun pytorch-wheels mirror:
# download.pytorch.org hung for 20+ min from AutoDL on 2026-12-15,
# and plain torchaudio==2.1.2 from PyPI needs libcudart.so.12.
VERIFIED_MINIMAL_DEPS = (
    "--find-links https://mirrors.aliyun.com/pytorch-wheels/cu118/",
    "faiss-cpu==1.9.0",
    "praat-parselmouth==0.4.7",
    "transformers==4.49.0",
    "librosa==0.10.2",
    "scipy==1.13.1",
    "soundfile",
    "torchaudio==2.1.2+cu118",
    "ffmpeg-python",  # infer/audio.py imports ffmpeg (slim pkg)
    "av",  # infer imports av (PyAV)
)
# fcpe f0 method needs torchfcpe; installed --no-deps because its
# metadata pulls a fresh torch (554 MB) over the image's torch.
# Chain verified live 2026-12-15: torchfcpe -> einops,
# local-attention -> rotary-embedding-torch, hyper-connections.
VERIFIED_FCPE_DEPS = (
    "--no-deps",
    "torchfcpe",
    "einops",
    "local-attention",
    "rotary-embedding-torch",
    "hyper-connections",
)

# Import names belonging to the fcpe chain only.  If an install leaves
# ONLY these missing, the core pipeline modules already import — the
# fix is reinstalling the small fcpe chain, never falling back to the
# full filtered package requirements (2026-12-16: verified set was OK,
# only torchfcpe missing, yet the fallback re-downloaded faiss-cpu
# 1.16.1 at 68 kB/s and stretched the deploy past 20 minutes).
FCPE_CHAIN_MODULES = frozenset({
    "torchfcpe", "einops", "local_attention", "local-attention",
    "rotary_embedding_torch", "rotary-embedding-torch",
    "hyper_connections", "hyper-connections",
})
CORE_RVC_MODULES = tuple(
    m for m in REQUIRED_RVC_MODULES if m not in FCPE_CHAIN_MODULES)


def core_missing_modules(missing: List[str]) -> List[str]:
    """Missing modules outside the fcpe chain (pipeline-critical)."""
    return [m for m in missing if m not in FCPE_CHAIN_MODULES]


def only_fcpe_missing(missing: List[str]) -> bool:
    """True when something is missing but only fcpe-chain modules."""
    return bool(missing) and not core_missing_modules(missing)


def is_verified_image(python_version: str, torch_version: str) -> bool:
    """True for the live-verified AutoDL image: py3.10 + torch 2.1.2."""
    py = str(python_version or "").strip()
    torch_v = str(torch_version or "").strip()
    return py.startswith("3.10") and torch_v.startswith("2.1.2")


def parse_env_probe(output: str) -> Tuple[str, str]:
    """Parse ``<python_version> <torch_version>`` probe output."""
    parts = str(output or "").strip().split()
    if len(parts) >= 2:
        return parts[0], parts[1]
    return (parts[0] if parts else ""), ""


def parse_missing_modules(output: str) -> List[str]:
    """Parse import-check output lines ``MISSING <module>[: detail]``."""
    missing: List[str] = []
    for line in str(output or "").splitlines():
        line = line.strip()
        if line.startswith("MISSING "):
            name = line[len("MISSING "):].split(":")[0].strip()
            if name and name not in missing:
                missing.append(name)
    return missing


def classify_deps_status(missing: List[str], pip_code: int = 0,
                         pip_tail: str = "") -> Tuple[bool, str]:
    """(ok, status) for a deps install + import verification.

    ``ok`` is True only when every required module imports.  A pip
    failure with all imports present (e.g. one optional pin failed)
    is reported but not fatal; missing modules always are.
    """
    if missing:
        status = (f"依赖验证失败: venv 里缺少模块 {', '.join(missing)}, "
                  "RVC 引擎无法加载, 服务只能直通假变声")
        if pip_code != 0:
            status += f" (pip 退出码 {pip_code})"
        if pip_tail.strip():
            status += f"\npip 输出尾部:\n{pip_tail.strip()[-800:]}"
        return False, status
    if pip_code != 0:
        return True, (f"依赖验证通过 (所需模块均可导入; pip 退出码 "
                      f"{pip_code}, 可能有个别非必需包未装上)")
    return True, "依赖验证通过 (faiss/soundfile/librosa/transformers/" \
                 "parselmouth/torchaudio/scipy/torchfcpe 均可导入)"


# Reasons that mean "not loaded yet" rather than "load failed": READY
# before any model is selected legitimately reports passthrough.
_PASSTHROUGH_WAITING_MARKERS = ("等待选择模型", "尚未加载", "等待首个")
_PASSTHROUGH_FAILURE_MARKERS = (
    "No module named", "未能加载", "构造/模型加载失败", "推理异常",
    "未设置", "不存在", "不像 RVC", "导入失败", "已回退直通",
    "管线未就绪", "使用直通引擎",
)


def passthrough_warning(engine_status, engine_name: str = "") -> Optional[str]:
    """Warning text when the engine is passthrough, else ``None``.

    Pure.  ``engine_status`` is the server's status dict (READY /
    MODEL_STATE / stats).  Mode ``rvc`` never warns (inference may
    simply not have run yet).  Passthrough warns when a model was
    selected but not loaded, or the reason shows a load failure;
    the initial "waiting for model selection" state does not warn.
    """
    status = engine_status if isinstance(engine_status, dict) else {}
    mode = str(status.get("mode") or "")
    if mode == "rvc":
        return None
    reason = str(status.get("reason") or "")
    model = status.get("model")
    model_loaded = bool(status.get("model_loaded"))
    failed = any(marker in reason
                 for marker in _PASSTHROUGH_FAILURE_MARKERS)
    waiting = any(marker in reason
                  for marker in _PASSTHROUGH_WAITING_MARKERS)
    if mode == "passthrough":
        if failed or (model and not model_loaded) or not waiting:
            detail = reason or "引擎处于直通模式"
            return ("RVC 引擎未加载, 当前是直通假变声 (只是简单变调, "
                    f"不是模型变声)。\n原因: {detail}\n"
                    "建议: 到云端页点「环境修复」重装依赖, "
                    "或重新一键部署; 修好前选模型/变声都不会是真变声。")
        return None
    if not status and str(engine_name or "").startswith("passthrough"):
        return ("RVC 引擎未加载, 当前是直通假变声 (只是简单变调, "
                "不是模型变声)。\n建议: 到云端页点「环境修复」重装依赖, "
                "或重新一键部署。")
    return None


def build_import_check_command(install_dir: str) -> str:
    """Remote command: import each required module in the venv python.

    Prints ``OK <module>`` / ``MISSING <module>: <error>`` per module
    and always exits 0; the caller parses with
    :func:`parse_missing_modules`.
    """
    install_dir = _validate_install_dir(install_dir)
    q = shlex.quote(install_dir)
    modules = ",".join(REQUIRED_RVC_MODULES)
    script = (
        "import importlib,sys\n"
        f"for name in {modules!r}.split(','):\n"
        "    try:\n"
        "        importlib.import_module(name); print('OK', name)\n"
        "    except Exception as exc:\n"
        "        print('MISSING', name + ':', exc)\n"
    )
    return (
        f"cd {q} && if [ -x .venv/bin/python ]; then PY=.venv/bin/python; "
        f"else PY=python3; fi; \"$PY\" -c {shlex.quote(script)}"
    )


def format_elapsed(seconds: float) -> str:
    """Human elapsed time for deploy phase logs (e.g. ``7分05秒``)."""
    total = max(0, int(round(seconds)))
    if total < 60:
        return f"{total}秒"
    minutes, secs = divmod(total, 60)
    if minutes < 60:
        return f"{minutes}分{secs:02d}秒"
    hours, minutes = divmod(minutes, 60)
    return f"{hours}小时{minutes:02d}分{secs:02d}秒"


class _PhaseTimer:
    """Log how long one deploy phase took (download/extract/deps).

    The progress panel already shows total elapsed; per-phase lines
    show where the minutes actually went.  Logs on exit even when
    the phase raised, so a failed download still reports its cost.
    """

    def __init__(self, log: Callable[[str], None], label: str):
        self._log = log
        self._label = label
        self._started = 0.0

    def __enter__(self) -> "_PhaseTimer":
        self._started = time.monotonic()
        return self

    def __exit__(self, *exc) -> bool:
        self._log(f"{self._label}阶段结束, 用时 "
                  f"{format_elapsed(time.monotonic() - self._started)}")
        return False


# ---------------------------------------------------------------------------
# Remote command builders (pure, unit-tested for quoting/guards)
# ---------------------------------------------------------------------------
def build_download_command(install_dir: str, url: str, filename: str) -> str:
    """Resume-capable download of the ModelScope package ON THE SERVER.

    The EA package is several GB and a single curl connection was the deploy
    bottleneck (7+ minutes, 2026-12-16), so prefer ``aria2c`` with
    8 connections when the image happens to ship it (no apt install:
    slow and risky on a rented box).  ``aria2c -c`` also resumes a
    sequentially-downloaded prefix left by curl/wget.  If aria2c
    fails *before* creating its ``.aria2`` control file, fall back
    to ``curl -C -``; if the control file exists the partial file
    may contain holes from segmented download, so curl must NOT
    append to it — the exit code propagates and the caller keeps
    the progress for the next deploy click.  Without aria2c:
    ``curl -C -`` (default meter shows speed/ETA), then ``wget -c``.
    The archive lands in ``<install_dir>/packages/<filename>``.
    """
    install_dir = _validate_install_dir(install_dir)
    if "/" in filename or filename in ("", ".", ".."):
        raise CloudError(f"包文件名不合法: {filename!r}")
    packages_dir = f"{install_dir}/packages"
    archive = f"{packages_dir}/{filename}"
    q_dir, q_archive, q_url = (shlex.quote(packages_dir),
                               shlex.quote(archive), shlex.quote(url))
    q_control = shlex.quote(archive + ".aria2")
    curl_cmd = (f"curl -L --fail --retry 5 --retry-delay 5 -C - "
                f"-o {q_archive} {q_url}")
    aria2_cmd = (
        f"aria2c -x 8 -s 8 -k 10M -c -m 5 --retry-wait=5 "
        f"--connect-timeout=30 --timeout=60 --file-allocation=none "
        f"--auto-file-renaming=false --allow-overwrite=true "
        f"--summary-interval=5 -d {q_dir} "
        f"-o {shlex.quote(filename)} {q_url}")
    return (
        f"mkdir -p {q_dir} && cd {q_dir} && "
        f"if command -v aria2c >/dev/null 2>&1; then "
        f"{aria2_cmd}; rc=$?; "
        f"if [ $rc -ne 0 ] && [ ! -f {q_control} ] && "
        f"command -v curl >/dev/null 2>&1; then "
        f"echo 'aria2c 下载失败, 改用 curl 断点续传…'; {curl_cmd}; "
        f"else exit $rc; fi; "
        f"elif command -v curl >/dev/null 2>&1; then {curl_cmd}; "
        f"elif command -v wget >/dev/null 2>&1; then "
        f"wget -c --tries=5 -O {q_archive} {q_url}; "
        f"else echo '服务器上没有 aria2c/curl/wget, 无法下载魔塔包' "
        f">&2; exit 127; fi"
    )


def archive_stem(filename: str) -> str:
    """Archive filename without its .zip/.7z suffix (extract dir name)."""
    name = str(filename or "")
    lowered = name.lower()
    for suffix in (".zip", ".7z"):
        if lowered.endswith(suffix):
            return name[: -len(suffix)]
    return name


def build_extract_command(install_dir: str, archive: str,
                          extract_dir: str) -> str:
    """Extract a .zip or .7z RVC package on the server.

    .zip (legacy EA packages): ``unzip`` first (C-speed; python
    zipfile extraction of ~6 GB was a visible deploy cost), but only
    after a python3 zipfile *validation* pass over the central
    directory refuses zip-slip members and symlink members (unzip
    would recreate symlinks, and a later member could then write
    through one out of the extract dir; zipfile.extractall never
    creates symlinks).  Without unzip, python3 zipfile extracts
    with a 1 MiB copy buffer.  Both paths skip the bundled Windows
    runtime/TEMP/__pycache__.  unzip exit 1 (warnings, e.g. stripped
    path specs) is tolerated — the caller verifies the RVC root.
    .7z (current EA packages): existing ``7z``/``7zz`` -> existing
    ``py7zr`` -> pip-install ``py7zr`` -> ``apt-get install
    p7zip-full`` as a last resort.  All paths are shell-quoted.
    """
    install_dir = _validate_install_dir(install_dir)
    for path, what in ((archive, "压缩包路径"), (extract_dir, "解压目录")):
        if not path.startswith(install_dir + "/"):
            raise CloudError(f"{what}不在安装目录内: {path!r}")
    q_archive, q_extract = shlex.quote(archive), shlex.quote(extract_dir)
    lowered = archive.lower()
    if lowered.endswith(".zip"):
        # Shared member filter + safety checks, run remotely.  The
        # validate-only mode is the guard in front of unzip; the
        # extract mode is the no-unzip fallback.
        zip_script = (
            "import os,shutil,stat,sys,zipfile\n"
            "archive,dest,mode=sys.argv[1],os.path.abspath(sys.argv[2]),sys.argv[3]\n"
            "z=zipfile.ZipFile(archive)\n"
            "names=[]\n"
            "for info in z.infolist():\n"
            "    n=info.filename\n"
            "    if ('/runtime/' in n or '/TEMP/' in n"
            " or '__pycache__' in n"
            " or n.startswith('runtime/') or n.startswith('TEMP/')):\n"
            "        continue\n"
            "    if os.path.commonpath([dest,os.path.abspath("
            "os.path.join(dest,n))])!=dest:\n"
            "        raise ValueError('zip-slip: '+n)\n"
            "    if stat.S_ISLNK(info.external_attr>>16):\n"
            "        raise ValueError('zip symlink member: '+n)\n"
            "    names.append(n)\n"
            "if mode=='extract':\n"
            "    for n in names:\n"
            "        target=os.path.join(dest,n)\n"
            "        if n.endswith('/'):\n"
            "            os.makedirs(target,exist_ok=True); continue\n"
            "        os.makedirs(os.path.dirname(target),exist_ok=True)\n"
            "        with z.open(n) as src, open(target,'wb') as dst:\n"
            "            shutil.copyfileobj(src,dst,1024*1024)\n"
        )
        q_script = shlex.quote(zip_script)
        validate = (f"python3 -c {q_script} {q_archive} {q_extract} validate")
        extract_py = (f"python3 -c {q_script} {q_archive} {q_extract} extract")
        return (
            f"mkdir -p {q_extract} && "
            f"if command -v unzip >/dev/null 2>&1; then "
            f"if python3 -c 'import zipfile' >/dev/null 2>&1; then "
            f"{validate} || exit 3; fi; "
            f"unzip -o -q {q_archive} -d {q_extract} "
            f"-x '*/runtime/*' '*/TEMP/*' '*/__pycache__/*' "
            f"'runtime/*' 'TEMP/*' '__pycache__/*'; "
            f"rc=$?; [ $rc -le 1 ]; "
            f"elif python3 -c 'import zipfile' >/dev/null 2>&1; then "
            f"{extract_py}; "
            f"else echo '无法解压 .zip: 无 unzip/python3 zipfile' >&2; "
            f"exit 127; fi"
        )
    if not lowered.endswith(".7z"):
        raise CloudError(f"不支持的 RVC 包格式 (只支持 .zip/.7z): {archive!r}")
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


def build_env_pack_extract_command(install_dir: str, archive: str) -> str:
    """Guarded extraction of a prebuilt-env tarball into ``.venv``.

    The pack must contain exactly a top-level ``.venv/`` tree.  A
    remote python3 pass validates every member before extracting:
    no absolute/traversing names, nothing outside ``.venv/``, no
    device/fifo members, hardlink targets inside ``.venv/``, and
    symlink targets either inside the tree or absolute system-python
    paths (a venv's ``bin/python`` legitimately points at the image
    interpreter, e.g. ``/root/miniconda3/bin/python``).  Extraction
    lands in ``.env-pack-tmp/`` first; only a tree containing
    ``.venv/bin/python`` is swapped into place, so a bad pack never
    destroys an existing venv.
    """
    install_dir = _validate_install_dir(install_dir)
    if not archive.startswith(install_dir + "/packages/"):
        raise CloudError(f"环境包路径不在安装目录 packages 内: {archive!r}")
    q_archive, q_install = shlex.quote(archive), shlex.quote(install_dir)
    script = (
        "import os,posixpath,shutil,sys,tarfile\n"
        "archive,dest=sys.argv[1],os.path.abspath(sys.argv[2])\n"
        "tmp=os.path.join(dest,'.env-pack-tmp')\n"
        "shutil.rmtree(tmp,ignore_errors=True); os.makedirs(tmp)\n"
        "allowed_abs=('/usr/','/opt/','/root/miniconda3/',"
        "'/root/.pyenv/','/home/')\n"
        "with tarfile.open(archive,'r:*') as tf:\n"
        "    members=tf.getmembers()\n"
        "    if not members: raise ValueError('empty env pack')\n"
        # No member may live under a symlinked dir: extraction would
        # write through the link, out of the validated tree.
        "    sym_dirs={posixpath.normpath(m.name) for m in members "
        "if m.issym()}\n"
        "    for m in members:\n"
        "        parts=posixpath.normpath(m.name).split('/')\n"
        "        for i in range(1,len(parts)):\n"
        "            if '/'.join(parts[:i]) in sym_dirs:\n"
        "                raise ValueError('env pack member under symlink: '"
        "+m.name)\n"
        "        name=posixpath.normpath(m.name)\n"
        "        if name.startswith('/') or name=='..' "
        "or name.startswith('../'):\n"
        "            raise ValueError('tar traversal: '+m.name)\n"
        "        if name!='.venv' and not name.startswith('.venv/'):\n"
        "            raise ValueError('env pack member outside .venv: '"
        "+m.name)\n"
        "        if m.isdev() or m.isfifo():\n"
        "            raise ValueError('env pack device member: '+m.name)\n"
        "        if m.islnk():\n"
        "            target=posixpath.normpath(m.linkname)\n"
        "            if target.startswith('/') or target.startswith('../') "
        "or not target.startswith('.venv/'):\n"
        "                raise ValueError('env pack hardlink escape: '"
        "+m.name)\n"
        "        if m.issym():\n"
        "            link=m.linkname\n"
        "            if os.path.isabs(link):\n"
        "                if not link.startswith(allowed_abs):\n"
        "                    raise ValueError('env pack symlink escape: '"
        "+m.name+' -> '+link)\n"
        "            else:\n"
        "                resolved=os.path.normpath(os.path.join("
        "tmp,os.path.dirname(name),link))\n"
        "                if os.path.commonpath([tmp,resolved])!=tmp:\n"
        "                    raise ValueError('env pack symlink escape: '"
        "+m.name+' -> '+link)\n"
        "    tf.extractall(tmp,members=members)\n"
        "if not os.path.lexists(os.path.join(tmp,'.venv','bin','python')):\n"
        "    raise ValueError('env pack has no .venv/bin/python')\n"
    )
    q_script = shlex.quote(script)
    return (
        f"mkdir -p {q_install}/packages && "
        f"if python3 -c {q_script} {q_archive} {q_install}; then "
        f"rm -rf {q_install}/.venv && "
        f"mv {q_install}/.env-pack-tmp/.venv {q_install}/.venv && "
        f"rm -rf {q_install}/.env-pack-tmp; "
        f"else rc=$?; rm -rf {q_install}/.env-pack-tmp; exit $rc; fi"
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
    """Download (on server) + extract the RVC package; return RVC root.

    Idempotent: if this package was already extracted and an RVC root
    is found, the download/extract is skipped.  If extraction fails
    over a pre-existing (possibly truncated) archive, the archive is
    deleted and downloaded once more from scratch.
    """
    filename = package["filename"]
    stem = archive_stem(filename)
    archive = f"{install_dir}/packages/{filename}"
    extract_dir = f"{install_dir}/rvc-package/{stem}"

    existing_root = _remote_find_rvc_root(client, extract_dir)
    if existing_root:
        log(f"RVC 包已解压, 跳过下载: {existing_root}")
        return existing_root

    for attempt in (1, 2):
        log(f"在服务器上下载魔塔包 {filename} (断点续传, 包较大请耐心等待)…")
        with _PhaseTimer(log, "下载"):
            code, tail = _run_streaming(
                client,
                build_download_command(install_dir, package["url"], filename),
                "下载魔塔包", log, timeout=7200,
            )
        if code != 0:
            # aria2 segmented partial: the file may contain holes, so
            # neither extraction nor curl-append is safe.  Keep the
            # progress; the next deploy click resumes via the .aria2
            # control file instead of deleting gigabytes.
            _c, ctrl_out, _e = _run(
                client,
                f"test -f {shlex.quote(archive + '.aria2')} && echo yes",
                timeout=30)
            if ctrl_out.strip() == "yes":
                raise CloudError(
                    f"下载魔塔包中断 (退出码 {code}), 已下载进度已保留, "
                    f"重新点「一键部署」即可断点续传。\n{tail[-1000:]}")
            # curl -C - on an already-complete file fails with a range
            # error; if the archive exists, let extraction judge it.
            _c, size_out, _e = _run(
                client, f"stat -c %s {shlex.quote(archive)} 2>/dev/null || echo 0",
                timeout=30)
            if not size_out.strip().isdigit() or int(size_out.strip()) == 0:
                raise CloudError(f"下载魔塔包失败 (退出码 {code}):\n{tail[-1500:]}")
            log("下载命令返回非零但压缩包已存在, 尝试直接解压…")
        log(f"解压 {filename} -> {extract_dir} …")
        with _PhaseTimer(log, "解压"):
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
            _run(client, f"rm -f {shlex.quote(archive)} "
                         f"{shlex.quote(archive + '.aria2')}", timeout=60)
            continue
        raise CloudError(
            "解压完成但未找到 RVC 根目录 (缺少 infer+configs 或 "
            f"infer/modules 特征), 请检查 {extract_dir} 的内容。\n{tail[-1000:]}")
    return None  # unreachable


def _verify_rvc_imports(client, install_dir: str,
                        log: Callable[[str], None]) -> List[str]:
    """Import-check required modules in the venv; return missing list."""
    code, out, err = _run(
        client, build_import_check_command(install_dir), timeout=300)
    missing = parse_missing_modules(out)
    if code != 0 and not out.strip():
        # The check itself blew up (no venv python, ...): treat every
        # module as unverified rather than claiming success.
        log(f"警告: 依赖导入检查未能运行 (退出码 {code}): "
            f"{(err or out).strip()[-300:]}")
        return list(REQUIRED_RVC_MODULES)
    if missing:
        log(f"警告: venv 缺少 RVC 必需模块: {', '.join(missing)}")
    else:
        log("依赖导入检查通过: " + ", ".join(REQUIRED_RVC_MODULES))
    return missing


def _pip_install_requirements(client, install_dir: str, lines: List[str],
                              filename: str, what: str,
                              log: Callable[[str], None]) -> Tuple[int, str]:
    """Write ``lines`` to a requirements file on the server and pip it."""
    # pip options (e.g. --no-deps in VERIFIED_FCPE_DEPS) must go on
    # the command line: inside a requirements file pip rejects them
    # ("Invalid requirement: --no-deps", live 2026-12-16).
    opts = [ln for ln in lines if ln.startswith("--")]
    reqs = [ln for ln in lines if not ln.startswith("--")]
    path = f"{install_dir}/{filename}"
    sftp = client.open_sftp()
    try:
        with sftp.open(path, "w") as fh:
            fh.write("\n".join(reqs) + "\n")
    finally:
        sftp.close()
    opt_str = (" " + " ".join(opts)) if opts else ""
    q = shlex.quote(install_dir)
    return _run_streaming(
        client,
        # --timeout/--retries: slow mirrors (68 kB/s seen live) must
        # not hang a deploy forever on one stalled connection; pip's
        # wheel cache stays enabled so redeploys reuse downloads.
        f"cd {q} && if [ -x .venv/bin/python ]; then "
        f".venv/bin/python -m pip install --timeout 60 --retries 5 "
        f"--prefer-binary{opt_str} -r {shlex.quote(path)}; "
        f"else python3 -m pip install --user --timeout 60 --retries 5 "
        f"--prefer-binary{opt_str} -r {shlex.quote(path)}; fi",
        what, log, timeout=3600,
    )


def _install_fcpe_chain(client, install_dir: str,
                        log: Callable[[str], None]) -> Tuple[int, str]:
    """Install the fcpe --no-deps chain; loud log + one retry.

    Previously the caller ignored this pip result entirely, so a
    failed fcpe install surfaced only as "torchfcpe missing" and
    triggered the full filtered-requirements fallback.
    """
    code, tail = _pip_install_requirements(
        client, install_dir, list(VERIFIED_FCPE_DEPS),
        "requirements-rvc-fcpe.txt", "安装 fcpe 依赖", log)
    if code != 0:
        log(f"警告: fcpe 依赖安装失败 (退出码 {code}), 重试一次…")
        code, tail = _pip_install_requirements(
            client, install_dir, list(VERIFIED_FCPE_DEPS),
            "requirements-rvc-fcpe.txt", "安装 fcpe 依赖 (重试)", log)
        if code != 0:
            log(f"警告: fcpe 依赖重试仍失败 (退出码 {code}): "
                f"{tail.strip()[-500:]}")
    return code, tail


def _try_env_pack(client, install_dir: str, env_pack: Dict[str, str],
                  log: Callable[[str], None]) -> bool:
    """Download+extract a prebuilt .venv pack; True = deps verified.

    Any failure (download, guarded extraction, import check) logs
    loudly and returns False so the caller falls back to pip —
    a bad/stale pack must never silently become a passthrough engine.
    """
    filename = env_pack["filename"]
    archive = f"{install_dir}/packages/{filename}"
    with _PhaseTimer(log, "环境包"):
        log(f"下载预置环境包 {filename} (装好的 .venv, 跳过 pip)…")
        code, tail = _run_streaming(
            client,
            build_download_command(install_dir, env_pack["url"], filename),
            "下载环境包", log, timeout=3600)
        if code != 0:
            log(f"警告: 环境包下载失败 (退出码 {code}), 回退 pip 安装依赖。"
                f"\n{tail[-800:]}")
            return False
        if env_pack["url"] == ENV_PACK_URL_NORMAL:
            # A stale pack on the host must be loud, not a silent
            # pip补装 minutes later.  Mismatch still proceeds: the
            # import check + pip fallback below repair it.
            code, out, _err = _run(
                client, f"sha256sum {shlex.quote(archive)}", timeout=300)
            digest = out.split()[0] if code == 0 and out.split() else ""
            if digest != ENV_PACK_SHA256_NORMAL:
                log("警告: 环境包哈希与预期不一致, 托管站上的环境包"
                    "可能不是最新版 (缺模块时将自动 pip 补装, "
                    f"部署会变慢)。实际 {digest[:16] or '未知'}…, "
                    f"预期 {ENV_PACK_SHA256_NORMAL[:16]}…")
        log(f"解压环境包 {filename} -> {install_dir}/.venv …")
        code, tail = _run_streaming(
            client, build_env_pack_extract_command(install_dir, archive),
            "解压环境包", log, timeout=1800)
        if code != 0:
            log(f"警告: 环境包解压失败 (退出码 {code}), 回退 pip 安装依赖。"
                f"\n{tail[-800:]}")
            return False
        missing = _verify_rvc_imports(client, install_dir, log)
        if not missing:
            log("环境包依赖导入检查通过, 跳过 pip 安装")
            return True
        if only_fcpe_missing(missing):
            log("环境包核心模块齐全, 仅缺 fcpe 链 "
                f"({', '.join(missing)}), 只补装 fcpe 依赖…")
            _install_fcpe_chain(client, install_dir, log)
            missing = _verify_rvc_imports(client, install_dir, log)
            if not missing:
                log("环境包 + fcpe 补装后导入检查通过, 跳过整套 pip")
                return True
        log(f"警告: 环境包导入检查未通过 (缺 {', '.join(missing)}), "
            "环境包可能与镜像不匹配, 回退 pip 安装依赖。")
        return False


def _install_package_dependencies(
    client, install_dir: str, rvc_root: Optional[str],
    log: Callable[[str], None], env_pack_url: str = "",
) -> Tuple[bool, str]:
    """Install RVC deps into the venv and verify the imports.

    Returns ``(deps_ok, status)``.  ``deps_ok`` is False when any
    module the pipeline needs still cannot import afterwards — the
    caller must surface that as a failed deployment, not success
    (2026-12-15: filtered py312 requirements failed pip wholesale,
    the failure was swallowed, and the engine silently fell back to
    passthrough pitch-shift).

    Strategy: on the live-verified AutoDL image (py3.10/torch2.1.2)
    install the pinned minimal set; otherwise install the filtered
    package requirements.  If the first attempt leaves modules
    missing, try the other set once.  Either way the result is
    decided by an import check in the venv python, not pip's exit
    code alone.
    """
    if not rvc_root:
        return False, ("未定位 RVC 包, 未安装 RVC 依赖, "
                       "服务只能直通假变声")

    # Cached-environment fast path: a redeploy over an existing venv
    # whose imports already verify needs no pip at all (the slow part
    # of every redeploy).  环境修复 deletes .venv first, so repair
    # still reinstalls from scratch.
    _c, venv_out, _e = _run(
        client,
        f"test -x {shlex.quote(install_dir)}/.venv/bin/python && echo yes",
        timeout=30)
    if venv_out.strip() == "yes":
        cached_missing = _verify_rvc_imports(client, install_dir, log)
        if not cached_missing:
            log("已有 venv 且依赖导入检查通过, 跳过 pip 安装 (缓存环境)")
            return classify_deps_status([], 0, "")
        if only_fcpe_missing(cached_missing):
            log("已有 venv 核心模块齐全, 仅缺 fcpe 链 "
                f"({', '.join(cached_missing)}), 只补装 fcpe 依赖…")
            fcpe_code, fcpe_tail = _install_fcpe_chain(
                client, install_dir, log)
            cached_missing = _verify_rvc_imports(client, install_dir, log)
            return classify_deps_status(
                cached_missing, fcpe_code, fcpe_tail)
        log("已有 venv 但核心模块缺失 "
            f"({', '.join(core_missing_modules(cached_missing))}), "
            "走完整依赖安装…")

    # Prebuilt environment pack: download a verified .venv instead
    # of pip-installing (the slow phase on a fresh instance).  Only
    # reached when no import-verified venv already exists; any pack
    # failure falls through to the pip path below.
    try:
        env_pack = env_pack_from_url(env_pack_url)
    except CloudError as exc:
        log(f"警告: {exc}, 忽略环境包, 走 pip 安装依赖。")
        env_pack = None
    if env_pack is not None and _try_env_pack(
            client, install_dir, env_pack, log):
        return classify_deps_status([], 0, "")

    # Probe the image to pick the install set.
    _c, probe_out, _e = _run(
        client,
        'python3 -c \'import sys; '
        'print(".".join(map(str, sys.version_info[:3])), end=" "); '
        "import torch; print(torch.__version__)' 2>/dev/null || "
        "python3 -c 'import sys; "
        'print(".".join(map(str, sys.version_info[:3])))\'',
        timeout=60)
    py_version, torch_version = parse_env_probe(probe_out)
    verified = is_verified_image(py_version, torch_version)
    if py_version:
        log(f"云端 Python {py_version}, torch {torch_version or '未知'}"
            + (" (已验证镜像, 使用固定最小依赖集)" if verified else ""))

    # Filtered package requirements (fallback set).
    filtered: List[str] = []
    skipped_count = 0
    for candidate in _REQUIREMENTS_CANDIDATES:
        code, out, _err = _run(
            client, f"cat {shlex.quote(rvc_root + '/' + candidate)}",
            timeout=60)
        if code == 0 and out.strip():
            log(f"使用包内依赖文件: {candidate}")
            kept, skipped = filter_requirements(out)
            skipped_count = len(skipped)
            for line in skipped:
                log(f"依赖过滤: {line}")
            if kept and not any(
                    line.lower().startswith("torchaudio")
                    for line in kept):
                kept = ["--find-links "
                        "https://mirrors.aliyun.com/pytorch-wheels/cu118/",
                        "torchaudio==2.1.2+cu118"] + kept
            filtered = kept
            break
    if not filtered:
        log("RVC 包内没有可用的 requirements 文件")

    attempts: List[Tuple[str, List[str], str]] = []
    if verified:
        attempts.append(("固定最小依赖集", list(VERIFIED_MINIMAL_DEPS),
                         "requirements-rvc-verified.txt"))
        if filtered:
            attempts.append(("过滤后的包内依赖", filtered,
                             "requirements-rvc-filtered.txt"))
    else:
        if filtered:
            attempts.append(("过滤后的包内依赖", filtered,
                             "requirements-rvc-filtered.txt"))
        attempts.append(("固定最小依赖集", list(VERIFIED_MINIMAL_DEPS),
                         "requirements-rvc-verified.txt"))

    pip_code, pip_tail = 0, ""
    missing: List[str] = list(REQUIRED_RVC_MODULES)
    for label, lines, filename in attempts:
        log(f"安装 RVC 依赖 ({label}, {len(lines)} 项"
            + (f", 已过滤 {skipped_count} 项" if label.startswith("过滤")
               else "")
            + "; 首次可能需要较久)…")
        pip_code, pip_tail = _pip_install_requirements(
            client, install_dir, lines, filename,
            f"安装 RVC 依赖 ({label})", log)
        if pip_code != 0:
            log(f"警告: {label} pip 安装失败 (退出码 {pip_code}), "
                "继续做导入检查确认实际缺失…")
        fcpe_code, fcpe_tail = _install_fcpe_chain(
            client, install_dir, log)
        missing = _verify_rvc_imports(client, install_dir, log)
        if not missing:
            break
        if only_fcpe_missing(missing):
            # Core modules import fine; only the fcpe chain is short.
            # One more targeted chain install, then stop — falling
            # back to the full filtered set here re-downloads the
            # whole stack for one small package (2026-12-16).
            log(f"警告: {label} 后核心模块齐全, 仅缺 fcpe 链 "
                f"({', '.join(missing)}), 只补装 fcpe 依赖, "
                "不回退整套依赖…")
            fcpe_code, fcpe_tail = _install_fcpe_chain(
                client, install_dir, log)
            missing = _verify_rvc_imports(client, install_dir, log)
            if missing:
                pip_code, pip_tail = fcpe_code, fcpe_tail
            break
        log(f"警告: {label} 后仍缺核心模块 "
            f"{', '.join(core_missing_modules(missing))}"
            + ("，尝试另一套依赖…" if label != attempts[-1][0] else ""))
    ok, status = classify_deps_status(missing, pip_code, pip_tail)
    if not ok:
        log("警告: " + status)
    return ok, status


def deploy_and_start(
    install_dir: str,
    server_port: int = DEFAULT_SERVER_PORT,
    gpu_type: str = DEFAULT_GPU_TYPE,
    package_url: str = "",
    env_pack_url: str = "",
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
    # User-edited package URL wins; empty falls back to GPU default.
    package = package_from_url(package_url, gpu_type)
    # Validate env-pack URL up front (bad link = fix the field, not a
    # half-finished deploy); empty means pip install path.
    env_pack = env_pack_from_url(env_pack_url)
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
            log(f"显卡类型: {gpu_type}, RVC 包: {package['filename']} "
                f"({package['url']})")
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
                    "env_pack_url": env_pack["url"] if env_pack else "",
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
        with _PhaseTimer(log, "依赖安装"):
            _run_checked(
                client,
                f"cd {q} && INSTALL_DIR={q} PORT={int(server_port)} "
                "bash src/server/deploy.sh install",
                "安装依赖", timeout=900,
            )
            deps_ok, deps_status = _install_package_dependencies(
                client, install_dir, rvc_root, log,
                env_pack_url=env_pack_url)
        log(f"依赖状态: {deps_status}")
        if not deps_ok:
            # Service still starts (so 环境修复 can fix it in place),
            # but the result is flagged: the GUI must not report this
            # deployment as a success — the engine would be passthrough.
            log("警告: RVC 依赖未就绪, 引擎将直通假变声。"
                "请点「环境修复」或重新一键部署。")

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
            "env_pack_url": env_pack["url"] if env_pack else "",
            "rvc_root": rvc_root or "",
            "deps_status": deps_status,
            "deps_ok": deps_ok,
        }
    finally:
        client.close()


def service_action(
    action: str,
    install_dir: str,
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
    install_dir: str,
    env_pack_url: str = "",
    log: Callable[[str], None] = lambda _msg: None,
    **connect_kwargs,
) -> str:
    """环境修复: recreate venv/deps, ensure dirs + token, restart.

    The downloaded RVC package under ``rvc-package/`` is kept; the
    venv is rebuilt (with ``--system-site-packages`` so the image
    PyTorch remains visible), the RVC package dependencies are
    reinstalled and import-verified, then the service restarts.
    The returned message contains 依赖验证失败 when modules are
    still missing, so the GUI can warn instead of claiming success.
    (Previously repair only reinstalled numpy — it could not fix a
    missing-faiss passthrough at all.)
    """
    install_dir = _validate_install_dir(install_dir)
    client = ssh_connect(**connect_kwargs)
    try:
        q = shlex.quote(install_dir)
        _c, marker, _e = _run(client, f"cat {q}/.rvc_package.json 2>/dev/null",
                              timeout=30)
        rvc_root: Optional[str] = None
        if marker.strip():
            log(f"已部署的 RVC 包信息: {marker.strip()[:300]}")
            try:
                rvc_root = json.loads(marker).get("rvc_root") or None
            except (ValueError, AttributeError):
                rvc_root = None
        if not rvc_root:
            # Fall back to re-detecting under the extracted package dir.
            rvc_root = _remote_find_rvc_root(
                client, f"{install_dir}/rvc-package")
            if rvc_root:
                log(f"重新定位 RVC 根目录: {rvc_root}")
        log("清理旧 venv 并重新安装依赖 (保留已下载的 RVC 包)…")
        _run_checked(client, f"rm -rf {q}/.venv && mkdir -p {q}/models", "清理环境")
        with _PhaseTimer(log, "依赖安装"):
            out = _run_checked(
                client,
                f"cd {q} && INSTALL_DIR={q} bash src/server/deploy.sh install",
                "重装依赖", timeout=900,
            )
            log(out.strip())
            deps_ok, deps_status = _install_package_dependencies(
                client, install_dir, rvc_root, log,
                env_pack_url=env_pack_url)
        log(f"依赖状态: {deps_status}")
        restart_out = _restart(client, install_dir)
        if not deps_ok:
            return (f"环境修复未完全成功: {deps_status}\n"
                    f"服务已重启但引擎仍是直通假变声。\n{restart_out}")
        return f"环境修复完成: {deps_status}\n{restart_out}"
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
    install_dir: str,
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
    install_dir: str,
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

    # SSH channel flow-control window.  Paramiko's default
    # (2 MB) can throttle the forwarded audio stream when the
    # game hogs CPU and window updates are delayed; 4 MB gives
    # the tunnel headroom without unbounded buffering.
    CHANNEL_WINDOW_SIZE = 4 * 1024 * 1024

    def _forward(self, local_sock: socket.socket) -> None:
        # Small audio frames must not wait on Nagle batching.
        try:
            local_sock.setsockopt(
                socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except (OSError, AttributeError):
            pass
        try:
            transport = self._client.get_transport()
            try:
                channel = transport.open_channel(
                    "direct-tcpip",
                    ("127.0.0.1", self.remote_port),
                    local_sock.getpeername(),
                    window_size=self.CHANNEL_WINDOW_SIZE,
                )
            except TypeError:
                # Older paramiko without window_size kwarg.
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

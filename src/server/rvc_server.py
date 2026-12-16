"""RVCLink cloud server (clean-room rebuild).

TCP server speaking the protocol in ``common/protocol.py``:

* token authentication on HELLO -> READY
* CONFIG stored per connection, acknowledged with STATS
* PING/PONG, MODELS_REQ/MODELS, SET_MODEL/MODEL_STATE
* chunked model UPLOAD (BEGIN/CHUNK/END) with SHA-256 verification
* MODEL_DELETE, AUDIO_IN -> engine -> AUDIO_OUT, ERROR, BYE

Run directly::

    python3 src/server/rvc_server.py --host 127.0.0.1 --port 8765 \
        --token-file token.txt --models-dir models

or as a module with ``src`` on ``PYTHONPATH``::

    PYTHONPATH=src python3 -m server.rvc_server --help

Real RVC inference is provided by an external engine adapter inside the
user's RVC environment (see ``engine.py``); the bundled default is a
NumPy passthrough so the streaming chain is testable anywhere.
"""

from __future__ import annotations

import argparse
import hashlib
import hmac
import logging
import os
import socket
import socketserver
import sys
import threading
import time
from pathlib import Path
from typing import Optional

# Allow running both as `python -m server.rvc_server` (src on PYTHONPATH)
# and as a plain script path (deploy.sh / manual runs).
if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from common import protocol as proto
    from server.engine import create_engine, run_engine
else:
    from common import protocol as proto
    from server.engine import create_engine, run_engine

log = logging.getLogger("rvc_server")

SERVER_VERSION = "1.0.0-cleanroom"
DEFAULT_PORT = 8765
DEFAULT_SAMPLE_RATE = 48000
MODEL_EXTENSIONS = {".pth", ".index"}
MAX_UPLOAD_SIZE = 2 * 1024 * 1024 * 1024  # 2 GiB ceiling for one model file
STATS_EVERY_N_FRAMES = 50


def safe_model_filename(name: str) -> Optional[str]:
    """Return a safe basename for an uploaded model, or ``None``.

    Rejects path separators, traversal, hidden files and extensions the
    model scanner does not understand.
    """
    if not name or not isinstance(name, str):
        return None
    base = os.path.basename(name.strip())
    if base != name.strip() or base in ("", ".", "..") or base.startswith("."):
        return None
    if "/" in base or "\\" in base or "\x00" in base:
        return None
    if Path(base).suffix.lower() not in MODEL_EXTENSIONS:
        return None
    return base


def scan_models(models_dir: Path, current_model: Optional[str] = None) -> list:
    """List models in ``models_dir`` as protocol-ready dicts.

    A ``.pth`` file is a model; a same-stem ``.index`` is its retrieval
    index and is folded into the entry.  An unpaired ``.index`` is still
    listed (so the user can see/delete it) with state ``缺少.pth``.
    """
    models_dir.mkdir(parents=True, exist_ok=True)
    entries = {}
    for path in sorted(models_dir.iterdir()):
        if not path.is_file() or path.name.endswith(".part"):
            continue
        suffix = path.suffix.lower()
        if suffix not in MODEL_EXTENSIONS:
            continue
        stem = path.stem
        entry = entries.setdefault(
            stem,
            {
                "name": stem,
                "source": "云端",
                "size": 0,
                "state": "可用",
                "files": [],
                "has_index": False,
            },
        )
        entry["size"] += path.stat().st_size
        entry["files"].append(path.name)
        if suffix == ".index":
            entry["has_index"] = True
    result = []
    for stem, entry in sorted(entries.items()):
        has_pth = any(f.lower().endswith(".pth") for f in entry["files"])
        if not has_pth:
            entry["state"] = "缺少.pth"
        elif current_model and stem == current_model:
            entry["state"] = "已加载"
        result.append(entry)
    return result


def find_model_files(models_dir: Path, name: str):
    """Resolve a model name to (pth_path, index_path); either may be None."""
    stem = Path(os.path.basename(str(name))).stem
    pth = models_dir / f"{stem}.pth"
    index = models_dir / f"{stem}.index"
    return (pth if pth.is_file() else None, index if index.is_file() else None)


class _Upload:
    def __init__(self, filename: str, size: int, sha256: str, part_path: Path):
        self.filename = filename
        self.size = size
        self.sha256 = sha256.lower()
        self.part_path = part_path
        self.received = 0
        self.handle = open(part_path, "wb")

    def write(self, data: bytes) -> None:
        self.handle.write(data)
        self.received += len(data)

    def abort(self) -> None:
        try:
            self.handle.close()
        except OSError:
            pass
        try:
            self.part_path.unlink(missing_ok=True)
        except OSError:
            pass

    def finish(self, models_dir: Path):
        """Verify size + SHA-256 and atomically move into place.

        Returns ``(ok, message)``.
        """
        self.handle.close()
        if self.received != self.size:
            self.part_path.unlink(missing_ok=True)
            return False, f"大小不匹配: 收到 {self.received} 字节, 预期 {self.size} 字节"
        digest = hashlib.sha256()
        with open(self.part_path, "rb") as fh:
            for block in iter(lambda: fh.read(1024 * 1024), b""):
                digest.update(block)
        if self.sha256 and not hmac.compare_digest(digest.hexdigest(), self.sha256):
            self.part_path.unlink(missing_ok=True)
            return False, "SHA-256 校验失败, 文件已丢弃"
        final = models_dir / self.filename
        os.replace(self.part_path, final)
        return True, f"上传完成: {self.filename} ({self.received} 字节)"


class RVCRequestHandler(socketserver.BaseRequestHandler):
    """One client connection."""

    def setup(self) -> None:
        super().setup()
        self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self._send_lock = threading.Lock()
        self.authenticated = False
        self.config: dict = {}
        self.current_model: Optional[str] = None
        self.upload: Optional[_Upload] = None
        self.audio_frames = 0
        self.last_inference_ms = 0.0
        self.last_output_sample_rate = DEFAULT_SAMPLE_RATE
        self.peer = f"{self.client_address[0]}:{self.client_address[1]}"

    # -- helpers -----------------------------------------------------------
    @property
    def server_cfg(self) -> "RVCServer":
        return self.server  # type: ignore[return-value]

    def send(self, msg_type: int, meta: Optional[dict] = None, binary: bytes = b"") -> None:
        with self._send_lock:
            proto.send_message(self.request, msg_type, meta or {}, binary)

    def send_error(self, code: str, message: str) -> None:
        try:
            self.send(proto.ERROR, {"code": code, "message": message})
        except OSError:
            pass

    def send_models(self) -> None:
        self.send(
            proto.MODELS,
            {
                "models": scan_models(self.server_cfg.models_dir, self.current_model),
                "current_model": self.current_model,
            },
        )

    def _engine_status(self) -> Optional[dict]:
        status = getattr(self.server_cfg.engine, "status", None)
        if callable(status):
            try:
                return status()
            except Exception:  # noqa: BLE001 - status must never break I/O
                log.exception("engine status() failed")
        return None

    def send_stats(self, extra: Optional[dict] = None) -> None:
        meta = {
            "sample_rate": self.last_output_sample_rate,
            "inference_ms": self.last_inference_ms,
            "audio_frames": self.audio_frames,
            "current_model": self.current_model,
            "engine": getattr(self.server_cfg.engine, "name", "unknown"),
            "engine_status": self._engine_status(),
            "server_ts": time.time(),
        }
        if extra:
            meta.update(extra)
        self.send(proto.STATS, meta)

    # -- main loop -----------------------------------------------------------
    def handle(self) -> None:
        log.info("connection from %s", self.peer)
        try:
            while True:
                frame = proto.recv_message(self.request)
                if frame is None:
                    break
                msg_type, meta, binary = frame
                if not self.dispatch(msg_type, meta, binary):
                    break
        except (proto.ProtocolError, ConnectionError, OSError) as exc:
            log.warning("connection %s ended: %s", self.peer, exc)
        finally:
            if self.upload is not None:
                self.upload.abort()
                self.upload = None
            log.info("connection closed: %s", self.peer)

    def dispatch(self, msg_type: int, meta: dict, binary: bytes) -> bool:
        """Handle one frame.  Returns False when the connection should close."""
        if msg_type == proto.HELLO:
            return self._on_hello(meta)
        if not self.authenticated:
            self.send_error("auth_required", "请先发送 HELLO 并通过令牌认证")
            return False

        handler = {
            proto.CONFIG: self._on_config,
            proto.PING: self._on_ping,
            proto.MODELS_REQ: lambda m, b: self.send_models() or True,
            proto.SET_MODEL: self._on_set_model,
            proto.UPLOAD_BEGIN: self._on_upload_begin,
            proto.UPLOAD_CHUNK: self._on_upload_chunk,
            proto.UPLOAD_END: self._on_upload_end,
            proto.MODEL_DELETE: self._on_model_delete,
            proto.AUDIO_IN: self._on_audio,
            proto.BYE: lambda m, b: False,
        }.get(msg_type)
        if handler is None:
            self.send_error(
                "unexpected_type", f"服务端不处理 {proto.describe(msg_type)} 消息"
            )
            return True
        return handler(meta, binary)

    # -- message handlers ----------------------------------------------------
    def _on_hello(self, meta: dict) -> bool:
        expected = self.server_cfg.token
        supplied = str(meta.get("token", ""))
        if expected and not hmac.compare_digest(supplied, expected):
            log.warning("auth failed from %s", self.peer)
            self.send_error("auth_failed", "令牌不正确")
            return False
        self.authenticated = True
        if isinstance(meta.get("config"), dict):
            self.config = dict(meta["config"])
        self.send(
            proto.READY,
            {
                "server_version": SERVER_VERSION,
                "protocol_version": proto.PROTOCOL_VERSION,
                "sample_rate": self.server_cfg.sample_rate,
                "channels": 1,
                "sample_format": "int16",
                "engine": getattr(self.server_cfg.engine, "name", "unknown"),
                "engine_status": self._engine_status(),
                "models": scan_models(self.server_cfg.models_dir, self.current_model),
                "capabilities": [
                    "config", "models", "upload", "model_delete",
                    "audio_stream", "ping", "extensions",
                    "output_sample_rate",
                ],
            },
        )
        log.info("authenticated: %s (client=%s)", self.peer, meta.get("client", "?"))
        return True

    def _on_config(self, meta: dict, _binary: bytes) -> bool:
        config = meta.get("config") if isinstance(meta.get("config"), dict) else meta
        self.config = dict(config)
        # Extension hook: config["extensions"] is stored and forwarded to
        # the engine untouched.  The 咬字 algorithm is intentionally not
        # implemented in this rebuild; this is its reserved entry point.
        log.debug("config updated from %s: %s", self.peer, sorted(self.config))
        self.send_stats({"config_applied": True, "config": self.config})
        return True

    def _on_ping(self, meta: dict, _binary: bytes) -> bool:
        self.send(
            proto.PONG,
            {
                "id": meta.get("id"),
                "client_ts": meta.get("client_ts"),
                "server_ts": time.time(),
                "inference_ms": self.last_inference_ms,
            },
        )
        return True

    def _on_set_model(self, meta: dict, _binary: bytes) -> bool:
        name = str(meta.get("name", "")).strip()
        pth, index = find_model_files(self.server_cfg.models_dir, name)
        if pth is None:
            self.send(
                proto.MODEL_STATE,
                {"name": name, "ok": False, "state": "不存在",
                 "message": f"云端没有模型 {name} (.pth), 请先上传"},
            )
            return True
        try:
            set_model = getattr(self.server_cfg.engine, "set_model", None)
            if callable(set_model):
                set_model(str(pth), str(index) if index else None)
        except Exception as exc:  # engine-side load failure
            log.exception("engine set_model failed")
            self.send(
                proto.MODEL_STATE,
                {"name": name, "ok": False, "state": "加载失败", "message": str(exc)},
            )
            return True
        self.current_model = pth.stem
        engine_status = self._engine_status() or {}
        passthrough = engine_status.get("mode") not in (None, "rvc")
        self.send(
            proto.MODEL_STATE,
            {
                "name": self.current_model,
                "ok": True,
                # Never claim plain 已加载 when the pipeline failed to
                # load and audio will only be pitch-shifted.
                "state": "已加载 (直通假变声)" if passthrough else "已加载",
                "has_index": index is not None,
                "engine": getattr(self.server_cfg.engine, "name", "unknown"),
                "engine_status": engine_status,
                "message": (
                    f"已切换到模型 {self.current_model}, 但 RVC 引擎未加载, "
                    f"当前是直通假变声: {engine_status.get('reason', '')}"
                    if passthrough else
                    f"已切换到模型 {self.current_model}"),
            },
        )
        self.send_models()
        return True

    def _on_upload_begin(self, meta: dict, _binary: bytes) -> bool:
        if self.upload is not None:
            self.upload.abort()
            self.upload = None
        filename = safe_model_filename(str(meta.get("name", "")))
        try:
            size = int(meta.get("size", -1))
        except (TypeError, ValueError):
            size = -1
        sha256 = str(meta.get("sha256", ""))
        if filename is None:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False,
                       "message": "文件名不合法: 只接受 .pth / .index 且不能包含路径"})
            return True
        if size < 0 or size > MAX_UPLOAD_SIZE:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "name": filename,
                       "message": f"文件大小不合法: {size}"})
            return True
        self.server_cfg.models_dir.mkdir(parents=True, exist_ok=True)
        part_path = self.server_cfg.models_dir / f".{filename}.part"
        self.upload = _Upload(filename, size, sha256, part_path)
        self.send(proto.UPLOAD_STATE,
                  {"state": "ready", "ok": True, "name": filename,
                   "received": 0, "size": size})
        log.info("upload begin %s (%d bytes) from %s", filename, size, self.peer)
        return True

    def _on_upload_chunk(self, meta: dict, binary: bytes) -> bool:
        if self.upload is None:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "message": "尚未开始上传 (缺少 UPLOAD_BEGIN)"})
            return True
        if self.upload.received + len(binary) > self.upload.size:
            name = self.upload.filename
            self.upload.abort()
            self.upload = None
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "name": name,
                       "message": "收到的数据超过声明大小, 上传已取消"})
            return True
        self.upload.write(binary)
        self.send(proto.UPLOAD_STATE,
                  {"state": "receiving", "ok": True, "name": self.upload.filename,
                   "received": self.upload.received, "size": self.upload.size})
        return True

    def _on_upload_end(self, meta: dict, _binary: bytes) -> bool:
        if self.upload is None:
            self.send(proto.UPLOAD_STATE,
                      {"state": "error", "ok": False, "message": "尚未开始上传 (缺少 UPLOAD_BEGIN)"})
            return True
        upload, self.upload = self.upload, None
        ok, message = upload.finish(self.server_cfg.models_dir)
        self.send(proto.UPLOAD_STATE,
                  {"state": "complete" if ok else "error", "ok": ok,
                   "name": upload.filename, "received": upload.received,
                   "size": upload.size, "message": message})
        log.info("upload end %s ok=%s: %s", upload.filename, ok, message)
        if ok:
            self.send_models()
        return True

    def _on_model_delete(self, meta: dict, _binary: bytes) -> bool:
        name = str(meta.get("name", "")).strip()
        pth, index = find_model_files(self.server_cfg.models_dir, name)
        if pth is None and index is None:
            self.send(proto.MODEL_STATE,
                      {"name": name, "ok": False, "state": "不存在",
                       "message": f"云端没有模型 {name}"})
            return True
        removed = []
        for path in (pth, index):
            if path is not None:
                path.unlink(missing_ok=True)
                removed.append(path.name)
        stem = Path(os.path.basename(name)).stem
        if self.current_model == stem:
            self.current_model = None
            set_model = getattr(self.server_cfg.engine, "set_model", None)
            if callable(set_model):
                try:
                    set_model(None, None)
                except Exception:
                    log.exception("engine set_model(None) failed")
        self.send(proto.MODEL_STATE,
                  {"name": stem, "ok": True, "state": "已删除",
                   "message": f"已删除 {', '.join(removed)}"})
        self.send_models()
        log.info("model deleted %s by %s", removed, self.peer)
        return True

    def _on_audio(self, meta: dict, binary: bytes) -> bool:
        sample_rate = int(meta.get("sample_rate") or self.server_cfg.sample_rate)
        try:
            pcm_out, stats = run_engine(
                self.server_cfg.engine, binary, self.config, sample_rate
            )
        except Exception as exc:
            log.exception("engine processing failed")
            self.send_error("engine_error", f"音频处理失败: {exc}")
            return True
        self.audio_frames += 1
        self.last_inference_ms = float(stats.get("inference_ms", 0.0))
        # Actual downlink rate (config output_sample_rate if the
        # client requested one, else the input rate for old clients).
        try:
            out_rate = int(stats.get("sample_rate") or sample_rate)
        except (TypeError, ValueError):
            out_rate = sample_rate
        self.last_output_sample_rate = out_rate
        self.send(
            proto.AUDIO_OUT,
            {
                "seq": meta.get("seq"),
                "sample_rate": out_rate,
                "input_sample_rate": sample_rate,
                "channels": 1,
                "inference_ms": self.last_inference_ms,
                "server_ts": time.time(),
                "client_ts": meta.get("client_ts"),
            },
            pcm_out,
        )
        if self.audio_frames % STATS_EVERY_N_FRAMES == 0:
            self.send_stats()
        return True


class RVCServer(socketserver.ThreadingTCPServer):
    daemon_threads = True
    allow_reuse_address = True

    def __init__(
        self,
        address,
        token: str = "",
        models_dir: Path = Path("models"),
        sample_rate: int = DEFAULT_SAMPLE_RATE,
        engine=None,
    ):
        self.token = token
        self.models_dir = Path(models_dir)
        self.models_dir.mkdir(parents=True, exist_ok=True)
        self.sample_rate = sample_rate
        self.engine = engine if engine is not None else create_engine()
        super().__init__(address, RVCRequestHandler)


def create_server(
    host: str = "127.0.0.1",
    port: int = DEFAULT_PORT,
    token: str = "",
    models_dir: Path = Path("models"),
    sample_rate: int = DEFAULT_SAMPLE_RATE,
    engine=None,
) -> RVCServer:
    """Build (but do not start) a server; used by tests and main()."""
    return RVCServer((host, port), token=token, models_dir=models_dir,
                     sample_rate=sample_rate, engine=engine)


def _read_token(args) -> str:
    if args.token:
        return args.token
    if args.token_file:
        path = Path(args.token_file)
        if path.is_file():
            return path.read_text(encoding="utf-8").strip()
        log.warning("token file %s not found", path)
    return os.environ.get("RVC_TOKEN", "").strip()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="RVCLink cloud server (clean-room rebuild)")
    parser.add_argument("--host", default="127.0.0.1",
                        help="bind address (default 127.0.0.1; use an SSH tunnel, "
                             "or 0.0.0.0 only behind a firewall)")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token", default="",
                        help="auth token (prefer --token-file; argv is visible in ps)")
    parser.add_argument("--token-file", default="",
                        help="file containing the auth token")
    parser.add_argument("--models-dir", default="models",
                        help="directory holding .pth/.index models")
    parser.add_argument("--sample-rate", type=int, default=DEFAULT_SAMPLE_RATE)
    parser.add_argument("--engine-module", default="",
                        help="'module:Class' or '/path/adapter.py:Class' inside your "
                             "RVC environment; default: NumPy passthrough")
    parser.add_argument("--rvc-package-root", default="",
                        help="root of a downloaded RVC package (or set "
                             "RVC_PACKAGE_ROOT); the package adapter lazily "
                             "loads its pipeline and falls back to "
                             "passthrough with a status reason")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )
    token = _read_token(args)
    if not token:
        log.warning("no token configured — any client that can reach the port "
                    "will be accepted. Set --token-file for real deployments.")
    engine = create_engine(args.engine_module or None,
                           package_root=args.rvc_package_root or None)
    server = create_server(
        host=args.host, port=args.port, token=token,
        models_dir=Path(args.models_dir), sample_rate=args.sample_rate,
        engine=engine,
    )
    log.info("RVCLink server %s listening on %s:%d, models=%s, engine=%s",
             SERVER_VERSION, args.host, args.port, args.models_dir,
             getattr(engine, "name", type(engine).__name__))
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("shutting down")
    finally:
        server.shutdown()
        server.server_close()
        close = getattr(engine, "close", None)
        if callable(close):
            close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

"""Local bridge between the C++ ImGui UI (PanelUI) and the Python core.

Architecture (see docs/cpp-ui-bridge.md): the Python core stays the
single owner of inference / audio / device / cloud logic.  PanelUI is
a separate process that only renders controls and sends commands.

Transport: TCP on the loopback interface with newline-delimited JSON
(NDJSON), one JSON object per line, UTF-8.  TCP was chosen over UDP
(model/device lists must not be truncated or reordered) and over
Windows named pipes (Python's standard library has no named-pipe
server, while ``socket`` works everywhere and in tests).

Wire format
-----------
Request   ``{"id": 1, "method": "ping", "params": {}}``
Response  ``{"id": 1, "ok": true, "result": {...}}``
Error     ``{"id": 1, "ok": false,
             "error": {"code": "unknown_method", "message": "..."}}``
Event     ``{"event": "state", "data": {...}}``   (server push, no id)

The first request on a connection must be ``hello`` carrying the
protocol version and, when the bridge was started with a token, that
token.  The bridge binds to loopback only; the token exists so other
local processes cannot drive the core when the launcher passes one
through the environment.

This module deliberately does not import the Qt adapter or the Tkinter
client: importing it must stay cheap and must not create any window.
The handler surface is injectable so the real Backend/AudioEngine can
be wired in later without changing the protocol.
"""

from __future__ import annotations

import argparse
import hmac
import json
import os
import socket
import socketserver
import sys
import threading
from pathlib import Path

from client.config import (
    PARAM_DEFS, clamp_params, load_config, save_config,
)

PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
MAX_LINE_BYTES = 1024 * 1024

# Keep in sync with client.app.APP_VERSION.  Importing client.app here
# would pull in tkinter/customtkinter and the whole legacy UI module,
# which the bridge process must avoid.
APP_VERSION = "2.0"


class BridgeError(Exception):
    """Protocol-level error returned to the UI as a structured error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _summary(state: dict) -> str:
    mode = "本地模式" if state.get("mode") == "local" else "云端模式"
    params = state.get("params") or {}
    return (f"核心已连接 · {mode} · {params.get('f0_method', 'rmvpe')} · "
            f"{params.get('precision_mode', 'auto')}")


class CoreBridgeHandler:
    """Command surface exposed to PanelUI.

    Step 2 was the minimal loop (hello/ping/get_state); step 3 adds
    mode switching and model selection.  Choices are persisted into
    the same config file the Qt/Tkinter clients use, so every UI
    sees the same mode/model.  Actually *using* a model on the
    server (upload / SET_MODEL) and starting audio still need the
    Backend/AudioEngine extraction; until then ``connected`` /
    ``streaming`` honestly report idle and a selected model is a
    recorded choice, not a claim that inference switched.

    Secrets are never included: the config loader strips them and
    this handler only copies an explicit allow-list of fields.
    """

    def __init__(self, config_loader=load_config,
                 config_saver=save_config):
        self._config_loader = config_loader
        self._config_saver = config_saver
        self._lock = threading.Lock()
        # PanelUI 在 hello 里报上自己的 exe 目录；模型文件夹建在
        # exe 旁边（与 RVCCloud 打包版一致），不往 C 盘用户目录塞。
        self._client_exe_dir = ""

    # -- models --------------------------------------------------------
    def _models_dir(self, cfg: dict) -> Path:
        raw = str(cfg.get("local_models_dir") or "").strip()
        if raw:
            configured = Path(raw).expanduser()
            # 旧默认是 ~/RVCCloudModels（C 盘用户目录）。配置里存的
            # 若正是这个旧默认，视为未自定义，改走 exe 旁边的目录；
            # 用户真正改过的自定义路径保持不变。
            old_default = Path.home() / "RVCCloudModels"
            if configured.resolve() != old_default.resolve():
                return configured
        if self._client_exe_dir:
            return Path(self._client_exe_dir) / "RVCCloudModels"
        if getattr(sys, "frozen", False):
            return Path(sys.executable).parent / "RVCCloudModels"
        # 源码联调且 UI 还没报 exe 目录时，用仓库根目录。
        return Path(__file__).resolve().parents[2] / "RVCCloudModels"

    def local_models(self, cfg: dict) -> list:
        """Group .pth/.index files by stem, like Backend.local_models."""
        directory = self._models_dir(cfg)
        entries: dict = {}
        try:
            # 目录不存在就建好，用户不用手动创建。
            directory.mkdir(parents=True, exist_ok=True)
            paths = sorted(directory.iterdir())
        except OSError:
            return []
        for path in paths:
            if path.is_file() and path.suffix.lower() in (".pth", ".index"):
                entry = entries.setdefault(path.stem, {
                    "name": path.stem, "source": "本地", "size": 0,
                    "state": "本地可用", "files": []})
                try:
                    entry["size"] += path.stat().st_size
                except OSError:
                    pass
                entry["files"].append(str(path))
        return list(entries.values())

    # -- state ---------------------------------------------------------
    def state(self) -> dict:
        cfg = self._config_loader()
        params = clamp_params(cfg.get("params", {}))
        mode = cfg.get("mode") if cfg.get("mode") in ("cloud", "local") \
            else "cloud"
        current = cfg.get("current_model")
        state = {
            "app_version": APP_VERSION,
            "protocol": PROTOCOL_VERSION,
            "mode": mode,
            "server_host": str(cfg.get("server_host", "127.0.0.1")),
            "server_port": int(cfg.get("server_port", 8765) or 8765),
            "mic_device": str(cfg.get("mic_device", "")),
            "output_device": str(cfg.get("output_device", "")),
            "wasapi_exclusive": bool(cfg.get("wasapi_exclusive", False)),
            "articulation_enabled": bool(
                cfg.get("articulation_enabled", False)),
            "local_rvc_root": str(cfg.get("local_rvc_root", "")),
            "local_models_dir": str(self._models_dir(cfg)),
            "esp32_ip": str(cfg.get("esp32_ip", "")),
            "params": params,
            "param_defs": PARAM_DEFS,
            "models": self.local_models(cfg),
            "current_model": str(current) if current else None,
            # Live-session fields.  They become real once the bridge
            # hosts the Backend/AudioEngine; until then they report
            # the honest idle state instead of pretending to stream.
            "connected": False,
            "streaming": False,
        }
        state["summary"] = _summary(state)
        return state

    # -- persistence ---------------------------------------------------
    def _update_config(self, **changes) -> dict:
        with self._lock:
            cfg = dict(self._config_loader())
            cfg.update(changes)
            cfg["local_models_dir"] = str(self._models_dir(cfg))
            self._config_saver(cfg)
        return self.state()

    # -- commands --------------------------------------------------------
    def handle(self, method: str, params: dict) -> dict:
        if method == "hello":
            return self._hello(params)
        if method == "ping":
            state = self.state()
            return {"pong": True, "summary": state["summary"]}
        if method in ("get_state", "refresh_models"):
            return self.state()
        if method == "set_mode":
            return self._set_mode(params)
        if method == "select_model":
            return self._select_model(params)
        raise BridgeError("unknown_method", f"未知命令: {method}")

    def _set_mode(self, params: dict) -> dict:
        mode = str(params.get("mode", ""))
        if mode not in ("cloud", "local"):
            raise BridgeError("bad_params",
                              f"mode 必须是 cloud 或 local, 收到: {mode!r}")
        return self._update_config(mode=mode)

    def _select_model(self, params: dict) -> dict:
        name = str(params.get("name", "")).strip()
        if not name:
            raise BridgeError("bad_params", "select_model 需要 name")
        cfg = self._config_loader()
        known = {m["name"] for m in self.local_models(cfg)}
        if name not in known:
            raise BridgeError(
                "model_not_found",
                f"本地模型目录里没有 {name!r}, 请先刷新模型列表")
        return self._update_config(current_model=name)

    def _hello(self, params: dict) -> dict:
        protocol = params.get("protocol")
        if protocol != PROTOCOL_VERSION:
            raise BridgeError(
                "unsupported_protocol",
                f"协议版本不匹配: UI={protocol!r} 核心={PROTOCOL_VERSION}")
        exe_dir = str(params.get("exe_dir", "")).strip()
        if exe_dir and len(exe_dir) < 1024:
            self._client_exe_dir = exe_dir
        return {
            "protocol": PROTOCOL_VERSION,
            "app_version": APP_VERSION,
            "client": str(params.get("client", "")),
        }


class _Connection:
    """One PanelUI connection: request loop plus locked event push."""

    def __init__(self, sock: socket.socket, handler, token: str):
        self.sock = sock
        self.handler = handler
        self.token = token
        self._send_lock = threading.Lock()
        self._authed = not token
        self._hello_done = False

    def send(self, payload: dict) -> None:
        line = (json.dumps(payload, ensure_ascii=False) + "\n").encode("utf-8")
        with self._send_lock:
            self.sock.sendall(line)

    def serve(self) -> None:
        buffer = b""
        while True:
            chunk = self.sock.recv(65536)
            if not chunk:
                return
            buffer += chunk
            if len(buffer) > MAX_LINE_BYTES and b"\n" not in buffer:
                self._reply_error(None, "message_too_large",
                                  "单条消息超过 1 MiB 上限")
                return
            while b"\n" in buffer:
                raw, buffer = buffer.split(b"\n", 1)
                if not raw.strip():
                    continue
                if not self._dispatch(raw):
                    return

    def _reply_error(self, req_id, code: str, message: str) -> None:
        self.send({"id": req_id, "ok": False,
                   "error": {"code": code, "message": message}})

    def _dispatch(self, raw: bytes) -> bool:
        """Handle one line.  Returns False when the connection closes."""
        try:
            request = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError):
            self._reply_error(None, "bad_json", "请求不是合法的 UTF-8 JSON")
            return True
        if not isinstance(request, dict):
            self._reply_error(None, "bad_request", "请求必须是 JSON 对象")
            return True

        req_id = request.get("id")
        method = str(request.get("method", ""))
        params = request.get("params") or {}
        if not isinstance(params, dict):
            self._reply_error(req_id, "bad_request", "params 必须是对象")
            return True

        if method == "hello":
            if self.token:
                supplied = str(params.get("token", ""))
                if not hmac.compare_digest(supplied, self.token):
                    self._reply_error(req_id, "unauthorized",
                                      "bridge token 不正确")
                    return False
                self._authed = True
        elif not self._hello_done:
            self._reply_error(req_id, "hello_required",
                              "第一条命令必须是 hello")
            return True
        elif not self._authed:
            self._reply_error(req_id, "unauthorized", "尚未通过 token 校验")
            return False

        try:
            result = self.handler.handle(method, params)
        except BridgeError as exc:
            self._reply_error(req_id, exc.code, exc.message)
            return True
        except Exception as exc:  # surfaced to the UI, never swallowed
            self._reply_error(req_id, "internal_error", str(exc))
            return True

        self.send({"id": req_id, "ok": True, "result": result})
        if method == "hello":
            self._hello_done = True
            # Push the initial state so the UI can render immediately
            # and so server->UI events are exercised from day one.
            self.send({"event": "state", "data": self.handler.state()})
        return True


class UiBridgeServer(socketserver.ThreadingTCPServer):
    """Loopback-only NDJSON bridge server (one thread per UI)."""

    daemon_threads = True
    allow_reuse_address = True

    def __init__(self, address=(DEFAULT_HOST, DEFAULT_PORT),
                 handler=None, token: str = ""):
        host = address[0]
        if host not in ("127.0.0.1", "::1", "localhost"):
            raise ValueError(
                f"UI bridge 只允许绑定回环地址, 收到: {host!r}")
        self.bridge_handler = handler or CoreBridgeHandler()
        self.token = token
        self._connections: set[_Connection] = set()
        self._connections_lock = threading.Lock()
        super().__init__(address, _RequestHandler)

    def broadcast(self, event: str, data: dict) -> None:
        """Push an event to every connected UI (future state updates)."""
        with self._connections_lock:
            connections = list(self._connections)
        for conn in connections:
            try:
                conn.send({"event": event, "data": data})
            except OSError:
                pass


class _RequestHandler(socketserver.BaseRequestHandler):
    def handle(self):  # noqa: D102 - socketserver entry point
        server: UiBridgeServer = self.server  # type: ignore[assignment]
        conn = _Connection(self.request, server.bridge_handler, server.token)
        with server._connections_lock:
            server._connections.add(conn)
        try:
            conn.serve()
        except (ConnectionError, OSError):
            pass
        finally:
            with server._connections_lock:
                server._connections.discard(conn)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="RVCLink Python 核心 ↔ PanelUI 本地桥接服务")
    parser.add_argument(
        "--host", default=os.environ.get(
            "RVCLINK_UI_BRIDGE_HOST", DEFAULT_HOST),
        help="绑定地址 (仅回环, 默认 127.0.0.1)")
    parser.add_argument(
        "--port", type=int,
        default=int(os.environ.get("RVCLINK_UI_BRIDGE_PORT", DEFAULT_PORT)),
        help=f"监听端口 (默认 {DEFAULT_PORT})")
    parser.add_argument(
        "--token",
        default=os.environ.get("RVCLINK_UI_BRIDGE_TOKEN", ""),
        help="可选校验 token (也可由环境变量 RVCLINK_UI_BRIDGE_TOKEN 提供)")
    args = parser.parse_args(argv)

    server = UiBridgeServer((args.host, args.port), token=args.token)
    host, port = server.server_address[:2]
    print(f"UI bridge listening on {host}:{port} "
          f"(protocol {PROTOCOL_VERSION}, token "
          f"{'required' if args.token else 'not required'})", flush=True)
    try:
        server.serve_forever(poll_interval=0.2)
    except KeyboardInterrupt:
        pass
    finally:
        server.shutdown()
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

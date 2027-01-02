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

The handler hosts the headless ``client.service.Backend`` (the same
business layer the Qt window uses, minus Qt), so PanelUI drives the
real devices / models / audio path.  No window is created here.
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
import time
from pathlib import Path

from client.config import (
    F0_METHODS, FX_DEFS, PARAM_DEFS, PRECISION_MODES, PRESET_NAMES,
    NOTES_TEXT, apply_preset, clamp_params, fx_state,
    load_config, save_config,
)
from client import cloud as cloud_mod
from client.service import Backend
from client.ssh_parse import parse_ssh_command

PROTOCOL_VERSION = 1
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18765
MAX_LINE_BYTES = 1024 * 1024

from client.service import APP_VERSION  # noqa: E402


class BridgeError(Exception):
    """Protocol-level error returned to the UI as a structured error."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def _summary(state: dict) -> str:
    if state.get("mode") == "local":
        return "核心已连接 · 本地模式"
    params = state.get("params") or {}
    return (f"核心已连接 · 云端模式 · {params.get('f0_method', 'rmvpe')} · "
            f"{params.get('precision_mode', 'auto')}")


class CoreBridgeHandler:
    """Command surface exposed to PanelUI, backed by service.Backend.

    Long operations (connect / upload+use model / start streaming)
    run on a worker thread; the command returns immediately with
    ``busy`` set and progress arrives as pushed ``state`` events
    (``status_text`` / ``busy`` / ``streaming`` ...).  Secrets are
    never included in state: only an explicit allow-list is copied.
    """

    def __init__(self, config_loader=load_config,
                 config_saver=save_config, backend=None):
        self._config_loader = config_loader
        self._config_saver = config_saver
        self._lock = threading.Lock()
        self._client_exe_dir = ""
        self.backend = backend or Backend(
            cfg=config_loader(), config_saver=config_saver)
        self.status_text = ""
        self.busy = ""
        self._last_stats: dict = {}
        self._broadcast = None  # set by UiBridgeServer
        self._last_broadcast = 0.0
        b = self.backend
        self.cloud_log: list = []
        self.deploy = {"running": False, "step": "",
                       "started_at": 0.0, "done": False,
                       "ok": False, "message": "尚未部署"}
        self.autodl_balance = "余额: 未查询"
        self.articulation_status = "云端干声: 未检测"
        self.last_preset = ""
        self.recording = {"active": False, "elapsed": 0.0,
                          "peak_db": -120.0}
        self._record_cancel = threading.Event()
        self._host_key_prompt = None
        self._host_key_event = threading.Event()
        self._host_key_answer = False
        self.bridge = {"running": False, "ip": "", "packets": 0,
                       "send_errors": 0, "ack": False, "rtt_ms": None,
                       "status": "桥接: 未启动"}
        self._bridge_stop = threading.Event()
        self._bridge_gen = 0
        self._ack_seq = -1
        self._ack_t = 0.0
        threading.Thread(target=self._discover_esp32, daemon=True,
                         name="esp32-discover").start()
        b.status.connect(self._on_status)
        b.log.connect(self._on_log)
        b.models_changed.connect(self._on_models)
        b.stats.connect(self._on_stats)
        b.disconnected.connect(self._on_disconnected)
        # 主机密钥确认：推给 PanelUI 弹窗，用户确认后唤醒工作线程。
        b.confirm_host_key_handler = self._confirm_host_key

    # -- backend event sinks -------------------------------------------
    def _on_status(self, text):
        if text.startswith("__upload_progress__:"):
            # __upload_progress__:<pct>:<sent_mb>:<total_mb>:<name>
            parts = text.split(":", 4)
            if len(parts) == 5:
                text = (f"上传模型 {parts[4]} {parts[1]}% "
                        f"({parts[2]}/{parts[3]} MB)")
        self.status_text = text
        self._emit_state()

    def _on_log(self, text):
        import time as _time
        line = f"{_time.strftime('%H:%M:%S')} {text}"
        self.cloud_log.append(line)
        del self.cloud_log[:-60]
        self._on_status(text)

    def _confirm_host_key(self, hostname, key_name, fingerprint):
        self._host_key_prompt = {
            "hostname": str(hostname), "key_name": str(key_name),
            "fingerprint": str(fingerprint)}
        self._host_key_answer = False
        self._host_key_event.clear()
        self._emit_state()
        answered = self._host_key_event.wait(timeout=180)
        self._host_key_prompt = None
        self._emit_state()
        return bool(answered and self._host_key_answer)

    def _on_models(self, models):
        self.backend.remote_models = list(models or [])
        self._emit_state()

    def _on_stats(self, meta):
        if isinstance(meta, dict):
            self._last_stats = meta
            status = meta.get("engine_status")
            if isinstance(status, dict) and \
                    "articulation_pad_cloud" in status:
                where = ("本地服务干声"
                         if self.backend.state.get("mode") == "local"
                         else "云端干声")
                self.articulation_status = (
                    f"{where}: ✓ 有效"
                    if status["articulation_pad_cloud"]
                    else f"{where}: 无 (请录制)")
        self._emit_state(throttle=1.0)

    def _on_disconnected(self, reason):
        b = self.backend
        if b.streaming:
            b.streaming = False
            b.audio.stop()
        self.status_text = f"连接已断开: {reason}"
        self._emit_state()

    def _emit_state(self, throttle=0.0):
        if self._broadcast is None:
            return
        now = time.monotonic()
        if throttle and now - self._last_broadcast < throttle:
            return
        self._last_broadcast = now
        try:
            self._broadcast("state", self.state())
        except Exception:
            pass

    # -- models dir ------------------------------------------------------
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

    def _sync_models_dir(self):
        directory = self._models_dir(self.backend.state)
        self.backend.state["local_models_dir"] = str(directory)
        return directory

    # -- state -----------------------------------------------------------
    def state(self) -> dict:
        b = self.backend
        s = b.state
        self._sync_models_dir()
        try:
            local = b.local_models()
        except OSError:
            local = []
        remote = []
        for m in b.remote_models or []:
            entry = dict(m)
            entry.setdefault("source",
                             "本地服务" if s.get("mode") == "local"
                             else "云端")
            entry.setdefault("size", 0)
            remote.append(entry)
        params = clamp_params(s.get("params", {}))
        client = b.client
        state = {
            "app_version": APP_VERSION,
            "protocol": PROTOCOL_VERSION,
            "mode": s.get("mode") if s.get("mode") in ("cloud", "local")
                    else "cloud",
            "server_host": str(s.get("server_host", "127.0.0.1")),
            "server_port": int(s.get("server_port") or 8765),
            "mic_device": str(s.get("mic_device", "")),
            "output_device": str(s.get("output_device", "")),
            "bridge_device": str(s.get("bridge_device", "")),
            "input_devices": [d["label"] for d in b.input_devices],
            "output_devices": [d["label"] for d in b.output_devices],
            "wasapi_exclusive": bool(s.get("wasapi_exclusive", False)),
            "articulation_enabled": bool(
                s.get("articulation_enabled", False)),
            "local_rvc_root": str(s.get("local_rvc_root", "")),
            "local_models_dir": str(s.get("local_models_dir", "")),
            "esp32_ip": str(s.get("esp32_ip", "")),
            "params": params,
            "param_defs": PARAM_DEFS,
            "f0_methods": F0_METHODS,
            "precision_modes": PRECISION_MODES,
            "preset_names": PRESET_NAMES,
            "last_preset": self.last_preset,
            "fx": fx_state(params),
            "fx_defs": [
                {"name": name, "label": label,
                 "params": [{"key": k, "label": l, "min": mn, "max": mx,
                             "default": d, "unit": u}
                            for k, l, mn, mx, d, u in defs]}
                for name, label, defs in FX_DEFS],
            "models": local,
            "remote_models": remote,
            "current_model": str(s.get("current_model") or "") or None,
            "connected": bool(client is not None and client.connected),
            "streaming": bool(b.streaming),
            "audio_active": bool(b.audio.active),
            "cloud": {
                "preset": str(s.get("cloud_preset", "")),
                "presets": list(cloud_mod.CLOUD_PRESETS),
                "preset_hint": getattr(b, "cloud_preset_hint", ""),
                "host": str(s.get("cloud_host", "")),
                "port": str(s.get("cloud_port", "22")),
                "user": str(s.get("cloud_user", "root")),
                "has_password": bool(s.get("cloud_password")),
                "key_path": str(s.get("cloud_key_path", "")),
                "ssh_command": str(s.get("ssh_command", "")),
                "install_dir": str(s.get("cloud_install_dir", "")),
                "gpu_type": str(s.get("gpu_type", "")),
                "gpu_types": list(cloud_mod.GPU_TYPES),
                "tunnel_active": b.tunnel_active(),
                "has_token": bool(s.get("server_token")),
                "log": list(self.cloud_log),
                "deploy": {
                    "running": self.deploy["running"],
                    "step": self.deploy["step"],
                    "elapsed": int(time.monotonic()
                                   - self.deploy["started_at"])
                    if self.deploy["running"] else
                    self.deploy.get("elapsed", 0),
                    "done": self.deploy["done"],
                    "ok": self.deploy["ok"],
                    "message": self.deploy["message"],
                },
                "autodl_endpoint": str(
                    s.get("autodl_endpoint", "")),
                "has_autodl_token": bool(s.get("autodl_token")),
                "autodl_balance": self.autodl_balance,
                "notes": NOTES_TEXT,
            },
            "host_key_prompt": self._host_key_prompt,
            "busy": self.busy,
            "status_text": self.status_text,
            "stats": self._stats(),
            "accel": self._accel(),
            "articulation_status": self.articulation_status,
            "recording": dict(self.recording),
            "bridge": dict(self.bridge),
        }
        state["summary"] = _summary(state)
        if state["streaming"]:
            state["summary"] += " · 变声中"
        return state

    def _stats(self) -> dict:
        b = self.backend
        client = b.client
        now = time.monotonic()
        rtt = client.last_rtt_ms if client else None
        inference = b.last_inference_ms
        sample_ms = float(
            b.state.get("params", {}).get("sample_length", 0.3)) * 1000
        buffer_ms = round(b.audio.buffer_ms, 1)
        return {
            "rtt_ms": rtt,
            "inference_ms": inference,
            "buffer_ms": buffer_ms,
            "dropped": b.audio.dropped_blocks,
            "underruns": b.audio.underruns,
            "recent_dropped": b.audio.recent_drops.count(now),
            "recent_underruns": b.audio.recent_underruns.count(now),
            "e2e_ms": (round(sample_ms + rtt + inference + buffer_ms)
                       if rtt is not None and inference is not None
                       else None),
            "loaded_model": str(
                (client.loaded_model if client else "") or ""),
        }

    def _accel(self) -> dict:
        status = (self._last_stats or {}).get("engine_status")
        if not isinstance(status, dict):
            client = self.backend.client
            ready = (client.ready_info or {}) if client else {}
            status = ready.get("engine_status")
        if not isinstance(status, dict):
            return {"detected": False}
        return {
            "detected": True,
            "cuda_graph": bool(status.get("cuda_graph")),
            "prewarm": bool(status.get("cuda_graph_prewarm")),
            "precision": str(status.get("precision") or ""),
            "precision_mode": str(
                status.get("precision_mode") or "auto"),
            "precision_ok": status.get("precision_ok", True)
                            is not False,
            "model_loaded": bool(status.get("model_loaded")),
            "pad": status.get("articulation_pad_cloud"),
        }

    # -- persistence -----------------------------------------------------
    def _persist(self) -> dict:
        with self._lock:
            self._sync_models_dir()
            self.backend.save_config_file()
        return self.state()

    # -- async ops ---------------------------------------------------------
    def _run_async(self, label, fn):
        if self.busy:
            raise BridgeError("busy", f"正在{self.busy}, 请稍候")
        self.busy = label
        self.status_text = f"{label}…"

        def work():
            try:
                message = fn()
                if message:
                    self.status_text = message
            except Exception as exc:  # surfaced via status_text
                self.status_text = f"{label}失败: {exc}"
            finally:
                self.busy = ""
                self._emit_state()

        snapshot = self.state()
        threading.Thread(target=work, daemon=True,
                         name=f"bridge-{label}").start()
        return snapshot

    # -- commands ----------------------------------------------------------
    def handle(self, method: str, params: dict) -> dict:
        b = self.backend
        s = b.state
        if method == "hello":
            return self._hello(params)
        if method == "ping":
            # 带上界面会无条件读取的字段，避免旧版界面每 5 秒
            # 被 ping 响应清空 ESP32 IP/预设高亮/干声状态
            return {"pong": True,
                    "summary": self.state()["summary"],
                    "esp32_ip": str(s.get("esp32_ip", "")),
                    "last_preset": self.last_preset,
                    "host_key_prompt": self._host_key_prompt,
                    "articulation_status": self.articulation_status}
        if method in ("get_state", "refresh_models"):
            return self.state()
        if method == "refresh_devices":
            note = b.refresh_devices()
            if "失败" in note or "未安装" in note:
                self.status_text = note
            else:
                self.status_text = (
                    f"输入设备 {len(b.input_devices)} 个，"
                    f"输出设备 {len(b.output_devices)} 个"
                    "（优先选 WASAPI 版）")
            return self.state()
        if method == "set_mode":
            return self._set_mode(params)
        if method == "select_model":
            return self._select_model(params)
        if method == "use_model":
            name = str(params.get("name", "")).strip()
            if not name:
                raise BridgeError("bad_params", "use_model 需要 name")
            s["current_model"] = name
            self._persist()
            return self._run_async(
                f"切换模型 {name}",
                lambda: b.use_model(name, progress=self._upload_progress))
        if method == "upload_model":
            name = str(params.get("name", "")).strip()
            if not name:
                raise BridgeError("bad_params", "upload_model 需要 name")
            return self._run_async(
                f"上传模型 {name}",
                lambda: self._upload_model(name))
        if method == "record_articulation":
            return self._run_async("录制干声",
                                   self._record_articulation)
        if method == "cancel_recording":
            self._record_cancel.set()
            return self.state()
        if method == "set_device":
            kind = str(params.get("kind", ""))
            label = str(params.get("label", ""))
            key = {"mic": "mic_device",
                   "output": "output_device",
                   "bridge": "bridge_device"}.get(kind)
            if key is None or not label:
                raise BridgeError("bad_params",
                                  "set_device 需要 kind=mic|output|bridge 与 label")
            s[key] = label
            return self._persist()
        if method == "set_esp32_ip":
            value = str(params.get("value", "")).strip()
            # 空提交不覆盖已发现/已保存的 IP（防闪烁消失）
            if value:
                s["esp32_ip"] = value
            return self._persist()
        if method == "start_bridge":
            return self._start_bridge(params)
        if method == "stop_bridge":
            return self._stop_bridge()
        if method == "set_wasapi":
            s["wasapi_exclusive"] = bool(params.get("value"))
            return self._persist()
        if method == "set_articulation":
            s["articulation_enabled"] = bool(params.get("value"))
            return self._persist()
        if method == "set_param":
            return self._set_params({str(params.get("key", "")):
                                     params.get("value")})
        if method == "set_params":
            values = params.get("values")
            if not isinstance(values, dict):
                raise BridgeError("bad_params", "set_params 需要 values 对象")
            return self._set_params(values)
        if method == "set_fx":
            name = str(params.get("name", ""))
            key = str(params.get("key", ""))
            fx = fx_state(s.get("params", {}))
            if name not in fx or key not in fx[name]:
                raise BridgeError("bad_params",
                                  f"未知效果参数: {name}.{key}")
            fx[name][key] = params.get("value")
            return self._set_params({"fx": fx})
        if method == "fx_preset":
            preset = str(params.get("preset", ""))
            if preset not in ("minimal", "clear", "off"):
                raise BridgeError("bad_params",
                                  f"未知效果预设: {preset!r}")
            fx = fx_state(s.get("params", {}))
            for node in fx.values():
                node["enabled"] = False
            if preset == "minimal":
                fx["deesser"].update(enabled=True, amount=30)
                fx["limiter"].update(enabled=True, ceiling_db=-0.5)
            elif preset == "clear":
                fx["compressor"].update(enabled=True, threshold_db=-18,
                                        ratio=2.5, makeup_db=2)
                fx["limiter"].update(enabled=True, ceiling_db=-0.5)
            return self._set_params({"fx": fx})
        if method == "apply_preset":
            name = str(params.get("name", ""))
            if name not in PRESET_NAMES:
                raise BridgeError("bad_params", f"未知预设: {name!r}")
            rtt = b.client.last_rtt_ms if b.client else None
            merged = apply_preset(b.current_params(), name, rtt_ms=rtt)
            self.last_preset = name
            return self._set_params(merged)
        if method == "set_cloud_field":
            key = str(params.get("key", ""))
            allowed = {"cloud_host", "cloud_port", "cloud_user",
                       "cloud_password", "cloud_key_path",
                       "ssh_command", "cloud_install_dir",
                       "server_token", "autodl_token",
                       "autodl_endpoint"}
            if key not in allowed:
                raise BridgeError("bad_params",
                                  f"未知云端字段: {key!r}")
            s[key] = str(params.get("value", ""))
            return self._persist()
        if method == "recognize_ssh":
            try:
                parsed = parse_ssh_command(s.get("ssh_command", ""))
            except ValueError as exc:
                raise BridgeError("bad_params",
                                  f"识别登录指令失败: {exc}")
            b.apply_parsed_ssh(parsed)
            self._on_log(f"识别登录指令: {s['cloud_user']}"
                         f"@{parsed['host']}:{s['cloud_port']}")
            return self._persist()
        if method == "apply_cloud_preset":
            preset = str(params.get("preset", ""))
            if preset not in cloud_mod.CLOUD_PRESETS:
                raise BridgeError("bad_params",
                                  f"未知服务商预设: {preset!r}")
            merged = b.apply_cloud_preset(preset)
            self._on_log(f"已切换云端预设: {merged['preset']}"
                         " (已填 SSH 信息保留)")
            return self._persist()
        if method == "set_gpu_type":
            gpu = str(params.get("gpu_type", ""))
            if gpu not in cloud_mod.GPU_TYPES:
                raise BridgeError("bad_params",
                                  f"未知显卡类型: {gpu!r}")
            s["gpu_type"] = gpu
            b.on_gpu_type_changed()
            return self._persist()
        if method == "confirm_host_key":
            self._host_key_answer = bool(params.get("accept"))
            self._host_key_event.set()
            return self.state()
        if method in ("cloud_test", "cloud_probe_dir",
                      "cloud_detect_gpu", "toggle_tunnel",
                      "cloud_deploy", "cloud_service",
                      "cloud_repair", "cloud_delete",
                      "cloud_download_log", "cloud_balance"):
            return self._cloud_action(method, params)
        if method == "connect":
            def work():
                client = b.ensure_client()
                b.remote_models = client.request_models()
                ready = client.ready_info or {}
                return (f"连接成功: 引擎 {ready.get('engine', '?')}, "
                        f"模型 {len(b.remote_models)} 个")
            return self._run_async("连接服务器", work)
        if method == "disconnect":
            return self._run_async("断开连接", b.stop_streaming)
        if method == "start_streaming":
            return self._run_async("开始变声", b.start_streaming)
        if method == "stop_streaming":
            self.status_text = b.stop_streaming()
            return self.state()
        raise BridgeError("unknown_method", f"未知命令: {method}")

    def _upload_model(self, name):
        b = self.backend
        entry = next((m for m in b.local_models()
                      if m.get("name") == name), None)
        if entry is None:
            raise ValueError(
                f"本地模型目录里没有 {name}（已在云端的模型无需上传）")
        files = [Path(p) for p in entry.get("files", [])]
        files.sort(key=lambda p: 0 if p.suffix.lower() == ".pth"
                   else 1)
        client = b.ensure_client()
        for path in files:
            client.upload_model(
                path,
                progress=lambda sent, total, n=path.name:
                    self._upload_progress(sent, total, n))
        b.remote_models = client.request_models()
        return f"模型 {name} 已上传到云端"

    def _record_articulation(self):
        """录制约 5 秒干声并上传云端（与 Qt 版流程一致）。"""
        from client import app as legacy
        from client.service import sd
        b = self.backend
        s = b.state
        if b.streaming or b.audio.active:
            raise ValueError("变声进行中不能录制干声, 请先停止变声。")
        if sd is None:
            raise ValueError("未安装 sounddevice, 无法录制本地麦克风。")
        kwargs = {}
        if s.get("mode") != "local":
            kwargs = b.cloud_kwargs()
            missing = b.ssh_missing(kwargs)
            if missing:
                raise ValueError(f"还缺少 SSH 信息: {missing}")
        b.refresh_devices()
        mic = b.selected_device(b.input_devices, s.get("mic_device"))
        if mic is None:
            raise ValueError("未发现麦克风输入设备, 请检查后刷新设备。")
        try:
            default_index = sd.default.device[0]
        except Exception:
            default_index = None
        candidates = legacy.record_stream_candidates(
            mic, b.input_devices,
            float(s["params"]["sample_length"]),
            default_index=default_index)
        rate = candidates[0]["samplerate"]
        total_frames = int(rate * legacy.ARTICULATION_RECORD_SECONDS)
        used, chunks, recorded = {}, [], [0]
        self._record_cancel.clear()
        done_evt = threading.Event()

        def callback(data, frames, _time, _status):
            if self._record_cancel.is_set():
                return
            chunks.append(bytes(data))
            recorded[0] += frames
            if recorded[0] >= used.get("total_frames", total_frames):
                done_evt.set()

        self.recording = {"active": True, "elapsed": 0.0,
                          "peak_db": -120.0}
        self.articulation_status = "录制中… 请连续说话约 5 秒"
        self._emit_state()
        stream = None
        try:
            stream, cand, _errors = legacy.open_record_stream(
                sd, candidates, callback,
                wasapi_exclusive=bool(s.get("wasapi_exclusive")))
            used.update(cand)
            used["total_frames"] = int(
                cand["samplerate"]
                * legacy.ARTICULATION_RECORD_SECONDS)
            deadline = (time.monotonic()
                        + legacy.ARTICULATION_RECORD_SECONDS + 2)
            while (not done_evt.is_set()
                   and not self._record_cancel.is_set()
                   and time.monotonic() < deadline):
                done_evt.wait(timeout=0.1)
                cur_rate = used.get("samplerate", rate)
                self.recording = {
                    "active": True,
                    "elapsed": round(min(
                        recorded[0] / cur_rate,
                        legacy.ARTICULATION_RECORD_SECONDS), 1),
                    "peak_db": round(
                        legacy.pcm16_peak_dbfs(chunks[-1])
                        if chunks else -120.0),
                }
                self._emit_state(throttle=0.2)
        finally:
            self.recording = {"active": False, "elapsed": 0.0,
                              "peak_db": -120.0}
            if stream is not None:
                try:
                    stream.stop(); stream.close()
                except Exception:
                    pass
        if self._record_cancel.is_set():
            self.articulation_status = "录制已取消"
            return "干声录制已取消"
        cur_rate = used.get("samplerate", rate)
        cur_total = used.get("total_frames", total_frames)
        pcm = b"".join(chunks)[:cur_total * 2]
        peak_db = legacy.pcm16_peak_dbfs(pcm)
        seconds = len(pcm) / 2 / max(cur_rate, 1)
        if seconds < legacy.ARTICULATION_RECORD_SECONDS - 1.0:
            self.articulation_status = (
                f"录制不完整 (仅 {seconds:.1f} 秒), 未上传, 请重录")
            raise ValueError(self.articulation_status)
        if peak_db < -50.0:
            self.articulation_status = (
                f"没录到声音 ({seconds:.1f} 秒, "
                f"峰值 {peak_db:.0f} dBFS), 未上传")
            raise ValueError(
                "几乎没有声音, 未上传。请确认选对麦克风、没有静音, "
                "靠近麦克风连续说话重录。")
        if s.get("mode") == "local":
            root = Path(str(s.get("local_rvc_root", "")))
            folder = root / "rvc_articulation"
            if not folder.is_dir():
                raise ValueError(
                    "未检测到咬字算法文件夹 rvc_articulation, "
                    "请确认 RVC 根目录装有咬字算法。")
            local_path = folder / "articulation_pad.wav"
        else:
            from client.config import default_config_path
            local_path = (default_config_path().parent
                          / "articulation_pad.wav")
        legacy.write_wav_pcm16(local_path, pcm, cur_rate)
        if s.get("mode") == "local":
            self.articulation_status = (
                f"本地服务干声: ✓ 有效 ({seconds:.1f} 秒, "
                f"峰值 {peak_db:.0f} dBFS)")
            return "干声已保存到本地服务"
        self.articulation_status = (
            f"录制完成 ({seconds:.1f} 秒, 峰值 {peak_db:.0f} dBFS), "
            "正在上传云端…")
        self._emit_state()
        remote = cloud_mod.upload_articulation_pad(
            local_path, str(s.get("cloud_install_dir", "")).strip(),
            **kwargs)
        self.articulation_status = (
            f"干声已上传云端 ✓ ({seconds:.1f} 秒, "
            f"峰值 {peak_db:.0f} dBFS)")
        return (f"干声已上传到云端: {remote}。"
                "勾选「启用咬字算法」后开始变声即可生效。")

    def _cloud_action(self, method, params=None):
        params = params or {}
        b = self.backend
        s = b.state
        if method == "toggle_tunnel" and b.tunnel_active():
            b.tunnel.stop()
            b.tunnel = None
            self.status_text = "隧道已断开"
            self._on_log("隧道已断开")
            return self.state()
        try:
            kwargs = b.cloud_kwargs()
        except cloud_mod.CloudError as exc:
            raise BridgeError("bad_params", f"SSH 信息有误: {exc}")
        missing = b.ssh_missing(kwargs)
        if missing:
            raise BridgeError(
                "bad_params",
                f"还缺少 SSH 信息: {missing}（密码只保存在本次会话内存中）")
        if method == "cloud_test":
            return self._run_async(
                "SSH 测试连接",
                lambda: self._log_result(
                    cloud_mod.test_ssh(**kwargs)))
        if method == "cloud_probe_dir":
            def probe():
                result = cloud_mod.probe_remote_work_dir(**kwargs)
                s["cloud_install_dir"] = result["install_dir"]
                self._persist()
                return self._log_result(
                    result["message"] + " (可手动修改)")
            return self._run_async("测试连接并探测目录", probe)
        if method == "cloud_detect_gpu":
            def detect():
                result = cloud_mod.detect_gpu_remote(**kwargs)
                name = result.get("gpu_name") or "(未检测到)"
                recommended = result.get("recommended_gpu_type", "")
                if recommended:
                    s["gpu_type"] = recommended
                    b.on_gpu_type_changed()
                    self._persist()
                return self._log_result(
                    f"显卡检测: {name}, 推荐包类型: {recommended}"
                    " (已自动选中, 可手动改选)")
            return self._run_async("检测显卡", detect)
        if method == "cloud_balance":
            token = str(s.get("autodl_token", "")).strip()
            endpoint = str(s.get("autodl_endpoint", "")).strip()

            def balance():
                self.autodl_balance = cloud_mod.autodl_balance(
                    token, endpoint)
                return self.autodl_balance
            return self._run_async("查询 AutoDL 余额", balance)
        install_dir = str(s.get("cloud_install_dir", "")).strip()
        if method == "cloud_service":
            action = str(params.get("action", ""))
            labels = {"start": "启动服务", "stop": "停止服务",
                      "restart": "重启服务", "status": "刷新状态"}
            if action not in labels:
                raise BridgeError("bad_params",
                                  f"未知服务操作: {action!r}")
            return self._run_async(
                labels[action],
                lambda: self._log_result(cloud_mod.service_action(
                    action, install_dir=install_dir, **kwargs)))
        if method == "cloud_repair":
            def repair():
                msg = cloud_mod.repair_environment(
                    install_dir=install_dir,
                    env_pack_url=str(
                        s.get("cloud_env_pack_url", "")).strip(),
                    log=lambda text: b.log.emit(text), **kwargs)
                if "依赖验证失败" in msg or "未完全成功" in msg:
                    msg = ("警告: 环境修复后依赖仍未就绪, "
                           "引擎仍是直通假变声。\n" + msg)
                return self._log_result(msg)
            return self._run_async("环境修复", repair)
        if method == "cloud_delete":
            return self._run_async(
                "删除部署",
                lambda: self._log_result(
                    cloud_mod.delete_deployment(
                        install_dir=install_dir, **kwargs)))
        if method == "cloud_download_log":
            base = self._client_exe_dir or "."
            path = str(Path(base) / "rvccloud-server.log")
            return self._run_async(
                "下载日志",
                lambda: self._log_result(
                    f"日志已保存到 {cloud_mod.download_log(path, install_dir=install_dir, **kwargs)}"))
        if method == "cloud_deploy":
            return self._cloud_deploy(kwargs, install_dir)
        # toggle_tunnel: 建立隧道 + 自动读取令牌（与 Qt 版一致）
        try:
            local_port = int(s.get("server_port") or 8765)
        except (TypeError, ValueError):
            local_port = 8765
        install_dir = s.get("cloud_install_dir", "")
        fetch = not str(s.get("server_token", "")).strip()
        tunnel = cloud_mod.SSHTunnel(
            local_port=local_port, remote_port=8765, **kwargs)

        def establish():
            message = tunnel.start()
            b.tunnel = tunnel
            s["server_host"] = "127.0.0.1"
            s["server_port"] = str(local_port)
            warning = ""
            if fetch:
                try:
                    token = cloud_mod.fetch_token(install_dir,
                                                  **kwargs)
                    if token:
                        s["server_token"] = token
                        self._on_log(
                            "已自动读取云端令牌 (仅本次会话)")
                except Exception as exc:
                    warning = (f"自动读取云端令牌失败: {exc} "
                               "(可手动填写令牌, 或重新一键部署)")
            self._persist()
            return self._log_result(warning or message)
        return self._run_async("建立 SSH 隧道", establish)

    def _cloud_deploy(self, kwargs, install_dir):
        b = self.backend
        s = b.state
        if self.deploy["running"]:
            raise BridgeError("busy", "正在一键部署, 请等待部署完成")
        if not install_dir:
            raise BridgeError(
                "bad_params",
                "请先填写「远程工作目录」: 选预设会预填, "
                "也可点「探测目录」或手动填写。")
        from client.config import normalize_gpu_type
        gpu_type = normalize_gpu_type(s.get("gpu_type"))
        package_url = cloud_mod.migrate_package_url(
            s.get("cloud_package_url", ""), gpu_type)
        env_pack_url = str(s.get("cloud_env_pack_url", "")).strip()
        try:
            cloud_mod.env_pack_from_url(env_pack_url)
        except cloud_mod.CloudError as exc:
            raise BridgeError("bad_params",
                              f"环境包链接配置有误: {exc}")
        self.deploy = {"running": True, "step": "连接 SSH 并准备部署",
                       "started_at": time.monotonic(),
                       "done": False, "ok": False,
                       "message": "正在一键部署…"}

        def deploy_log(text):
            self.deploy["step"] = str(text)
            b.log.emit(text)

        def work():
            try:
                result = cloud_mod.deploy_and_start(
                    install_dir=install_dir, gpu_type=gpu_type,
                    package_url=package_url,
                    env_pack_url=env_pack_url,
                    log=deploy_log, **kwargs)
            except Exception as exc:
                self.deploy.update(
                    running=False, done=True, ok=False,
                    elapsed=int(time.monotonic()
                                - self.deploy["started_at"]),
                    message=f"部署失败: {exc}")
                self._emit_state()
                raise
            s["server_token"] = result["token"]
            s["server_host"] = "127.0.0.1"
            s["server_port"] = str(result.get("port") or "8765")
            self._on_log(f"部署完成, 状态: {result['status']}")
            if result.get("gpu_name"):
                self._on_log(
                    f"显卡: {result['gpu_name']} (部署包类型: "
                    f"{result.get('gpu_type')}, "
                    f"{result.get('package_file')})")
            if result.get("rvc_root"):
                self._on_log(f"RVC 根目录: {result['rvc_root']}")
            if result.get("deps_status"):
                self._on_log(f"依赖状态: {result['deps_status']}")
            if b.client is not None:
                b.client.disconnect()
                b.client = None
            deps_ok = result.get("deps_ok", True)
            # 自动建立隧道（与 Qt 版一致）
            tunnel_note = ""
            try:
                if b.tunnel_active():
                    b.tunnel.stop()
                    b.tunnel = None
                tunnel = cloud_mod.SSHTunnel(
                    local_port=int(s["server_port"]),
                    remote_port=8765, **kwargs)
                tunnel.start()
                b.tunnel = tunnel
                tunnel_note = "SSH 隧道已自动建立"
            except Exception as exc:
                tunnel_note = f"SSH 隧道建立失败: {exc}"
            self._persist()
            message = ("云端服务已部署并启动, " + tunnel_note
                       + ("" if deps_ok else
                          " (警告: RVC 依赖未就绪, 引擎将直通"
                          "假变声, 请点「环境修复」)"))
            self.deploy.update(
                running=False, done=True, ok=True,
                elapsed=int(time.monotonic()
                            - self.deploy["started_at"]),
                message=message)
            return self._log_result(message)
        return self._run_async("一键部署并启动云端", work)

    def _log_result(self, message):
        if message:
            self._on_log(message)
        return message

    def _upload_progress(self, sent, total, name=""):
        pct = sent * 100 // max(total, 1)
        self._on_status(
            f"__upload_progress__:{pct}:{sent / 1048576:.1f}:"
            f"{total / 1048576:.1f}:{name}")

    # -- ESP32 bridge ----------------------------------------------------
    def _discover_esp32(self):
        import socket as _s
        try:
            sk = _s.socket(_s.AF_INET, _s.SOCK_DGRAM)
            sk.setsockopt(_s.SOL_SOCKET, _s.SO_REUSEADDR, 1)
            sk.bind(("", 8767))
            while True:
                data, _addr = sk.recvfrom(128)
                if data.startswith(b"RVCBRIDGE"):
                    ip = data.decode(errors="ignore").split()[-1]
                    if self.backend.state.get("esp32_ip") != ip:
                        self.backend.state["esp32_ip"] = ip
                        # 立即持久化，避免 hello 重载配置时被
                        # 空值覆盖（IP 闪一下就消失）
                        try:
                            self._persist()
                        except Exception:
                            pass
                        self._emit_state()
        except Exception:
            pass

    def _start_bridge(self, params):
        b = self.backend
        s = b.state
        if self.bridge["running"]:
            raise BridgeError("busy", "桥接已在运行，先停止再重新开始")
        if b.streaming:
            raise BridgeError("busy", "云端变声运行中，请先停止再开始桥接")
        ip = str(params.get("ip") or s.get("esp32_ip", "")).strip()
        if not ip:
            raise BridgeError("bad_params", "请填写 ESP32 IP 地址")
        import ipaddress
        try:
            ipaddress.IPv4Address(ip)
        except ValueError:
            raise BridgeError("bad_params", "ESP32 IP 地址格式不正确")
        device = str(params.get("device") or s.get("bridge_device", ""))
        if "WASAPI" not in device:
            raise BridgeError("bad_params", "请选择 WASAPI 版音频输出设备")
        s["esp32_ip"] = ip
        s["bridge_device"] = device
        self._persist()
        stop = threading.Event()
        self._bridge_stop = stop
        self._bridge_gen += 1
        gen = self._bridge_gen
        self.bridge.update(running=True, ip=ip, packets=0,
                           send_errors=0, ack=False, rtt_ms=None,
                           status=f"桥接发送中 → {ip}:8766 "
                                  "(48k PCM，未确认接收)")

        def work():
            import socket
            sock = None
            try:
                # soundcard 的 COM 必须在采集线程初始化为 STA，
                # 否则 Error 0x800401f0 (CO_E_NOTINITIALIZED)
                try:
                    import ctypes
                    ctypes.windll.ole32.CoInitializeEx(None, 2)
                except Exception:
                    pass
                import warnings
                warnings.filterwarnings(
                    "ignore", message="data discontinuity.*")
                import soundcard as sc
                import numpy as np
                sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)

                def ack_loop():
                    sock.settimeout(0.5)
                    while not stop.is_set():
                        try:
                            d, _ = sock.recvfrom(64)
                        except Exception:
                            continue
                        if len(d) == 4 and int.from_bytes(
                                d, "little") == self._ack_seq:
                            rtt = (time.monotonic() - self._ack_t) * 1000
                            prev = self.bridge["rtt_ms"]
                            self.bridge["rtt_ms"] = (
                                rtt if prev is None
                                else prev * 0.7 + rtt * 0.3)
                            self.bridge["ack"] = True
                threading.Thread(target=ack_loop, daemon=True).start()
                seq = 0
                name = device.split("] ", 1)[-1].replace(
                    " (Windows WASAPI)", "")
                spk = next((x for x in sc.all_speakers()
                            if x.name in name or name in x.name), None)
                if spk is not None:
                    mic = sc.get_microphone(spk.id, include_loopback=True)
                else:
                    mic = next((x for x in sc.all_microphones()
                                if x.name in name or name in x.name), None)
                    if mic is None:
                        raise RuntimeError(f"找不到设备 {name}")
                # Mix 等输入通道可能不支持 48k 双声道，
                # 依次降级重试，避免 Error 0x100000001
                import contextlib
                stack = contextlib.ExitStack()
                rec = None
                last_err = None
                rec_sr = 48000
                for sr, ch in ((48000, 2), (48000, 1), (44100, 2),
                               (44100, 1)):
                    try:
                        rec = stack.enter_context(
                            mic.recorder(samplerate=sr, channels=ch))
                        rec_sr = sr
                        break
                    except Exception as exc:
                        last_err = exc
                if rec is None:
                    stack.close()
                    raise RuntimeError(
                        f"打开设备 {name} 失败: {last_err}")
                with stack:
                    while not stop.is_set():
                        # 每包固定 10ms；降级到 44.1k 时按其
                        # 采样率取帧，再重采样回 48k 发给 ESP32，
                        # 否则音调偏移且延迟不断累积
                        # record 本身阻塞等满 10ms 数据，不要再
                        # sleep 人为限速，否则缓冲区溢出丢数据
                        # (data discontinuity)
                        data = rec.record(numframes=rec_sr // 100)
                        mono = data.mean(axis=1) if data.ndim > 1 else data
                        if rec_sr != 48000 and len(mono) > 1:
                            mono = np.interp(
                                np.linspace(0, len(mono) - 1, 480),
                                np.arange(len(mono)), mono)
                        pcm = (np.clip(mono, -1, 1) * 32767).astype(
                            "<i2").tobytes()
                        if seq % 20 == 0:
                            self._ack_t = time.monotonic()
                            self._ack_seq = seq
                        try:
                            sock.sendto(
                                (seq & 0xFFFFFFFF).to_bytes(4, "little")
                                + pcm, (ip, 8766))
                        except OSError:
                            self.bridge["send_errors"] += 1
                            continue
                        seq += 1
                        self.bridge["packets"] = seq
                        if seq % 100 == 0:
                            self.bridge["status"] = (
                                f"桥接发送中 → {ip}:8766 (48k PCM，"
                                f"已发 {seq} 包，"
                                + ("ESP32 已确认接收)"
                                   if self.bridge["ack"]
                                   else "未确认接收)"))
                            self._emit_state()
            except Exception as exc:
                if gen == self._bridge_gen:
                    self.bridge["status"] = f"桥接失败: {exc}"
            finally:
                # 停止后马上重启时，旧线程不能把新桥接的状态清掉
                if gen == self._bridge_gen:
                    self.bridge["running"] = False
                    self._emit_state()
                if sock is not None:
                    sock.close()
        threading.Thread(target=work, daemon=True,
                         name="esp32-bridge").start()
        return self.state()

    def _stop_bridge(self):
        self._bridge_gen += 1
        self._bridge_stop.set()
        self.bridge["running"] = False
        self.bridge["status"] = "桥接: 已停止"
        return self.state()

    def _set_mode(self, params: dict) -> dict:
        mode = str(params.get("mode", ""))
        if mode not in ("cloud", "local"):
            raise BridgeError("bad_params",
                              f"mode 必须是 cloud 或 local, 收到: {mode!r}")
        if self.backend.streaming:
            raise BridgeError("busy", "变声中不能切换模式, 请先停止")
        self.backend.state["mode"] = mode
        return self._persist()

    def _select_model(self, params: dict) -> dict:
        name = str(params.get("name", "")).strip()
        if not name:
            raise BridgeError("bad_params", "select_model 需要 name")
        self._sync_models_dir()
        known = {m["name"] for m in self.backend.local_models()}
        known |= {m.get("name") for m in self.backend.remote_models or []}
        if name not in known:
            raise BridgeError(
                "model_not_found",
                f"模型列表里没有 {name!r}, 请先刷新模型列表")
        self.backend.state["current_model"] = name
        state = self._persist()
        # Already connected: apply immediately (upload if needed).
        client = self.backend.client
        if client is not None and client.connected and not self.busy:
            return self._run_async(
                f"切换模型 {name}",
                lambda: self.backend.use_model(
                    name, progress=self._upload_progress))
        return state

    def _set_params(self, values: dict) -> dict:
        b = self.backend
        params = dict(b.state.get("params", {}))
        known = {d["key"] for d in PARAM_DEFS}
        known |= {"f0_method", "precision_mode", "fx"}
        for key, value in values.items():
            if key in known and value is not None:
                params[key] = value
        b.state["params"] = clamp_params(params)
        b.audio.volume = float(
            b.state["params"].get("local_output_volume", 1.0))
        state = self._persist()
        client = b.client
        if client is not None and client.connected:
            config = b.current_server_config()

            def send():
                try:
                    client.send_config(config)
                    self.status_text = "✓ 参数已下发"
                except Exception as exc:
                    self.status_text = f"参数下发失败: {exc}"
                self._emit_state()

            threading.Thread(target=send, daemon=True).start()
        return state

    def _hello(self, params: dict) -> dict:
        protocol = params.get("protocol")
        if protocol != PROTOCOL_VERSION:
            raise BridgeError(
                "unsupported_protocol",
                f"协议版本不匹配: UI={protocol!r} 核心={PROTOCOL_VERSION}")
        exe_dir = str(params.get("exe_dir", "")).strip()
        if exe_dir and len(exe_dir) < 1024:
            self._client_exe_dir = exe_dir
        # Pick up config changes made by other UIs since last time,
        # unless a session is live.
        b = self.backend
        if not b.streaming and not (
                b.client is not None and b.client.connected):
            keep_ip = str(b.state.get("esp32_ip", ""))
            try:
                b.apply_loaded_config(self._config_loader())
            except Exception:
                pass
            if keep_ip and not b.state.get("esp32_ip"):
                b.state["esp32_ip"] = keep_ip
            self._sync_models_dir()
            if not b.input_devices and not b.output_devices:
                try:
                    b.refresh_devices()
                except Exception:
                    pass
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
        self.bridge_handler._broadcast = self.broadcast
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

    def watchdog():
        # Same 1 s cadence as the Qt window's QTimer.
        handler = server.bridge_handler
        while True:
            time.sleep(1.0)
            try:
                handler.backend.audio.watchdog_tick(
                    handler.backend.streaming)
                if handler.backend.streaming:
                    handler._emit_state()
            except Exception:
                pass

    threading.Thread(target=watchdog, daemon=True,
                     name="bridge-watchdog").start()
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

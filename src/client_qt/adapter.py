"""Business adapter between the PySide6 UI and the existing core.

Core protection (see UI_MIGRATION.md): nothing here reimplements
audio, protocol, SSH/deploy, model or parameter logic.  It imports
and calls:

* ``client.cloud``           -- SSH, tunnel, deploy, presets, token
* ``client.protocol_client`` -- RVCClient wire protocol
* ``client.config``          -- PARAM_DEFS, presets, config file
* ``client.ssh_parse``       -- 登录指令 parsing
* ``client.app`` non-UI helpers/classes -- device enumeration,
  resampling, PlaybackGate, AdaptiveJitterBuffer, UnderrunWatchdog,
  RollingCounter, record-stream candidates, concealment, MMCSS /
  priority helpers.  ``client.app`` also contains the Tkinter UI;
  importing it does not create any window.  If tkinter/customtkinter
  are absent (Qt-only install), minimal stubs are installed first so
  the pure helpers still import -- the Tkinter UI itself is never
  instantiated from here.

Threading: ``Worker`` (QThread) runs blocking core calls;
``Backend`` exposes Qt signals so receiver/audio threads never touch
widgets.  The audio callbacks only enqueue/copy, exactly as in the
Tkinter client.
"""

from __future__ import annotations

import os
import queue
import shutil
import subprocess
import sys
import threading
import time
import types
from pathlib import Path

from PySide6.QtCore import QObject, QThread, Signal


def _stub_missing_tk() -> None:
    """Allow importing client.app helpers without tkinter/CTk installed."""
    try:
        import tkinter  # noqa: F401
        import customtkinter  # noqa: F401
        return
    except Exception:
        pass
    if "tkinter" not in sys.modules:
        tk = types.ModuleType("tkinter")
        for name in ("StringVar", "BooleanVar", "DoubleVar", "Toplevel",
                     "TclError"):
            setattr(tk, name, type(name, (Exception if name == "TclError"
                                         else object,), {}))
        for sub in ("filedialog", "messagebox", "ttk"):
            mod = types.ModuleType(f"tkinter.{sub}")
            sys.modules[f"tkinter.{sub}"] = mod
            setattr(tk, sub, mod)
        sys.modules["tkinter"] = tk
    if "customtkinter" not in sys.modules:
        ctk = types.ModuleType("customtkinter")
        ctk.CTk = object  # only used as RVCLinkApp base class
        sys.modules["customtkinter"] = ctk


_stub_missing_tk()

from client import app as legacy  # noqa: E402  (helpers only, no UI created)
from client import cloud as cloud_mod  # noqa: E402
from client.config import (  # noqa: E402
    F0_METHODS, GPU_TYPES, PARAM_DEFS, PRECISION_MODES,
    PRESET_NAMES, apply_preset,
    app_base_dir, build_server_config, clamp_params, default_config_path, load_config,
    normalize_gpu_type, preset_for_latency, save_config,
)
from client.protocol_client import ClientError, RVCClient, test_tcp_connection  # noqa: E402
from client.ssh_parse import parse_ssh_command  # noqa: E402

APP_VERSION = legacy.APP_VERSION
SAMPLE_RATE = legacy.SAMPLE_RATE
WIRE_IN_RATE = legacy.WIRE_IN_RATE
sd = legacy.sd
np = legacy.np


class Worker(QThread):
    """Run one blocking core call off the UI thread."""

    succeeded = Signal(object)
    failed = Signal(object)

    def __init__(self, fn, parent=None):
        super().__init__(parent)
        self._fn = fn

    def run(self):  # noqa: D102 - QThread entry
        try:
            result = self._fn()
        except Exception as exc:  # noqa: BLE001 - surfaced to UI
            self.failed.emit(exc)
        else:
            self.succeeded.emit(result)


class AudioEngine(QObject):
    """Streaming glue identical in behaviour to the Tkinter client.

    All DSP/buffer decisions come from client.app helpers/classes;
    this class only wires sounddevice streams <-> RVCClient the same
    way RVCLinkApp._start_audio/_on_audio_out/_output_callback do.
    """

    status = Signal(str)
    log = Signal(str)

    def __init__(self, backend: "Backend"):
        super().__init__()
        self.backend = backend
        self.active = False
        self._send_queue: "queue.Queue[tuple]" = queue.Queue(
            maxsize=legacy.SEND_QUEUE_MAX_BLOCKS)
        self._send_thread = None
        self._in_stream = None
        self._out_stream = None
        self._out_buffer = bytearray()
        self._out_lock = threading.Lock()
        self.out_rate = SAMPLE_RATE
        self.dropped_blocks = 0
        self.underruns = 0
        self.recent_drops = legacy.RollingCounter(60.0)
        self.recent_underruns = legacy.RollingCounter(60.0)
        self._mmcss_receiver_done = False
        self._last_out_sample = 0
        self._underrun_active = False
        self.started_at = 0.0
        self._gate = legacy.PlaybackGate()
        self._jitter = legacy.AdaptiveJitterBuffer()
        self.watchdog = legacy.UnderrunWatchdog()
        self.last_audio_out_at = None
        self.last_mic_send_at = None
        self._recovery_in_progress = False
        self._hard_retry_at = None
        self._generation = 0
        self._seq = 0
        # Set by the window before start(); read from audio threads.
        self.volume = 1.0
        self.sample_length = 0.1
        self.mic = None
        self.out = None
        self.wasapi_exclusive = False

    # -- counters ------------------------------------------------------
    def _note_dropped(self, count=1):
        if count > 0:
            self.dropped_blocks += count
            self.recent_drops.add(time.monotonic(), count)

    def _note_underrun(self, now):
        self.underruns += 1
        self.recent_underruns.add(now)
        self._jitter.note_underrun(now)

    def reset_counters(self):
        self.dropped_blocks = 0
        self.underruns = 0
        self.recent_drops.reset()
        self.recent_underruns.reset()

    @property
    def buffer_ms(self) -> float:
        with self._out_lock:
            n = len(self._out_buffer)
        return n / 2 / max(self.out_rate, 1) * 1000.0

    # -- lifecycle -------------------------------------------------------
    def start(self, preserve_state: bool = False) -> str:
        """Start mic->server->speaker. Returns '' or what's missing."""
        if sd is None:
            return ("未安装 sounddevice (pip install sounddevice)。\n"
                    "没有它无法采集麦克风/播放输出, 但连接、模型与参数功能不受影响。")
        if np is None:
            return "未安装 numpy (pip install numpy), 无法处理音频采样。"
        mic, out = self.mic, self.out
        if mic is None:
            return "未发现麦克风输入设备, 请检查设备连接后点「刷新设备」。"
        if out is None:
            return "未发现音频输出设备, 请检查设备连接后点「刷新设备」。"
        in_rate = mic["default_samplerate"] or SAMPLE_RATE
        self.out_rate = out["default_samplerate"] or SAMPLE_RATE
        block = legacy.streaming_input_blocksize(in_rate, self.sample_length)

        def _extra_for(dev):
            if (self.wasapi_exclusive
                    and "WASAPI" in str(dev.get("hostapi", "")).upper()
                    and hasattr(sd, "WasapiSettings")):
                return sd.WasapiSettings(exclusive=True)
            return None

        extra_out, extra_in = _extra_for(out), _extra_for(mic)
        if self.wasapi_exclusive and extra_out is None and extra_in is None:
            self.status.emit("WASAPI 独占已忽略: 当前设备不是 WASAPI 版, "
                             "请选择带 (Windows WASAPI) 的设备后再开启独占")
        self.reset_counters()
        self._last_out_sample = 0
        self._underrun_active = False
        self.started_at = time.monotonic()
        self._gate.reset()
        if not preserve_state:
            self._jitter.reset()
            self.watchdog.reset()
            self._hard_retry_at = None
        self.last_audio_out_at = self.started_at
        self.last_mic_send_at = None
        self._generation += 1
        generation = self._generation
        legacy.raise_process_priority()
        with self._out_lock:
            self._out_buffer.clear()
        while True:
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                break
        try:
            try:
                self._out_stream = sd.RawOutputStream(
                    samplerate=self.out_rate,
                    blocksize=legacy.OUTPUT_BLOCKSIZE,
                    device=out["index"], channels=1, dtype="int16",
                    callback=self._output_callback, latency="low",
                    extra_settings=extra_out)
            except Exception:
                self._out_stream = sd.RawOutputStream(
                    samplerate=self.out_rate,
                    blocksize=legacy.OUTPUT_BLOCKSIZE,
                    device=out["index"], channels=1, dtype="int16",
                    callback=self._output_callback,
                    extra_settings=extra_out)
            self._in_stream = sd.RawInputStream(
                samplerate=in_rate, blocksize=block, device=mic["index"],
                channels=1, dtype="int16",
                callback=lambda data, frames, t, s: self._input_callback(
                    data, in_rate, s),
                extra_settings=extra_in)
            self._out_stream.start()
            self._in_stream.start()
        except Exception as exc:
            self.stop()
            hint = ("\n提示: 已开启 WASAPI 独占, 可关闭后重试。"
                    if self.wasapi_exclusive else "")
            return f"音频设备打开失败: {exc}{hint}"
        self.active = True
        self._send_thread = threading.Thread(
            target=lambda: self._send_loop(generation),
            daemon=True, name="rvc-audio-send")
        self._send_thread.start()
        return ""

    def stop(self):
        self.active = False
        self._generation += 1
        for stream in (self._in_stream, self._out_stream):
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
        self._in_stream = self._out_stream = None
        with self._out_lock:
            self._out_buffer.clear()

    # -- audio callbacks (never touch UI) --------------------------------
    def _input_callback(self, data, in_rate, status):
        if status:
            self._note_dropped(1)
        self._note_dropped(legacy.put_drop_oldest(
            self._send_queue, (bytes(data), in_rate)))

    def _send_loop(self, generation):
        legacy.set_mmcss_pro_audio()
        client = self.backend.client
        while (self.active and generation == self._generation
               and client is not None and client.connected):
            try:
                raw_pcm, in_rate = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            pcm = legacy.resample_int16(raw_pcm, in_rate, WIRE_IN_RATE)
            self._seq += 1
            try:
                client.send_audio(pcm, self._seq, WIRE_IN_RATE)
                self.last_mic_send_at = time.monotonic()
            except Exception:
                break

    def on_audio_out(self, meta, pcm):
        """Receiver-thread callback: enqueue processed audio."""
        if not self._mmcss_receiver_done:
            self._mmcss_receiver_done = True
            legacy.set_mmcss_pro_audio()
        self.last_audio_out_at = time.monotonic()
        if meta.get("inference_ms") is not None:
            self.backend.last_inference_ms = float(meta["inference_ms"])
        volume = float(self.volume)
        if np is not None and volume != 1.0 and pcm:
            samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
            pcm = (np.clip(samples * volume, -32768, 32767)
                   ).astype("<i2").tobytes()
        pcm = legacy.resample_int16(
            pcm, legacy.audio_out_rate(meta), self.out_rate)
        if self.out_rate > 0:
            self._jitter.set_block_ms(
                len(pcm) / 2 / self.out_rate * 1000.0)
        with self._out_lock:
            self._out_buffer.extend(pcm)
            if legacy.trim_playback_buffer(
                    self._out_buffer, self.out_rate,
                    target_ms=self._jitter.target_ms,
                    max_ms=self._jitter.max_ms):
                self._note_dropped(1)

    def _output_callback(self, outdata, frames, _time_info, status):
        needed = frames * 2
        now = time.monotonic()
        self._jitter.poll(now)
        with self._out_lock:
            buffered = len(self._out_buffer)
            play = self._gate.decide(buffered, self.out_rate, now)
            if play:
                chunk = bytes(self._out_buffer[:needed])
                del self._out_buffer[:needed]
            else:
                chunk = b""
        if not play:
            if self._gate.primed:
                self._note_underrun(now)
            self._underrun_active = True
            self._last_out_sample = 0
            outdata[:] = b"\x00" * needed
            return
        if len(chunk) < needed:
            self._note_underrun(now)
            missing = (needed - len(chunk)) // 2
            chunk += legacy.decay_tail_pcm(
                self._last_out_sample, missing, self.out_rate)
            self._underrun_active = True
        elif self._underrun_active:
            chunk = legacy.fade_in_pcm(chunk, self.out_rate)
            self._underrun_active = False
        if len(chunk) >= 2 and np is not None:
            self._last_out_sample = int(
                np.frombuffer(chunk[-2:], dtype="<i2")[0])
        outdata[:] = chunk[:needed].ljust(needed, b"\x00")

    # -- watchdog (called from a QTimer on the UI thread) ------------------
    def watchdog_tick(self, streaming: bool):
        try:
            now = time.monotonic()
            if (self._hard_retry_at is not None and streaming
                    and not self.active and now >= self._hard_retry_at
                    and not self._recovery_in_progress):
                self._hard_retry_at = None
                self._recover("hard", retry=True)
            elif streaming and self.active and not self._recovery_in_progress:
                out_age = (now - self.last_audio_out_at
                           if self.last_audio_out_at is not None else None)
                mic_age = (now - self.last_mic_send_at
                           if self.last_mic_send_at is not None else None)
                client = self.backend.client
                action = self.watchdog.tick(
                    now, self.underruns, self.dropped_blocks,
                    self.buffer_ms, out_age, True,
                    last_mic_send_age_s=mic_age,
                    rtt_ms=(client.last_rtt_ms if client else None))
                if action:
                    self._recover(action)
        except Exception as exc:  # watchdog must never crash the app
            self.status.emit(f"欠载看门狗异常 (已忽略): {exc}")

    def _clear_send_queue(self):
        while True:
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                break

    def _recover(self, action, retry=False):
        if self._recovery_in_progress:
            return
        self._recovery_in_progress = True
        try:
            if action == "adapt":
                target = self._jitter.step_up(time.monotonic())
                self.reset_counters()
                cause = ("网络往返抖动"
                         if self.watchdog.last_trigger_reason == "rtt"
                         else "丢块/欠载增多")
                self.status.emit(
                    f"检测到{cause}, 已自动增大播放缓冲至 {target} ms "
                    "(不清缓冲, 不中断声音), 丢块/欠载计数已复位")
                return
            if action == "hard":
                self.stop()
                error = self.start(preserve_state=True)
                if error:
                    self.status.emit(
                        f"欠载自动恢复失败 (硬重启): {error} "
                        "连接与模型保持, 稍后自动重试一次")
                    self.log.emit(f"欠载看门狗硬重启失败: {error}")
                    if not retry:
                        self._hard_retry_at = (
                            time.monotonic()
                            + legacy.UnderrunWatchdog.COOLDOWN_SEC)
                    return
            else:
                with self._out_lock:
                    self._out_buffer.clear()
                self._gate.reset()
                self._clear_send_queue()
                self._last_out_sample = 0
                self._underrun_active = False
                self.last_audio_out_at = time.monotonic()
            self.reset_counters()
            self.status.emit(
                "检测到欠载异常, 已自动恢复 "
                f"({'硬重启音频流' if action == 'hard' else '软同步缓冲'}, "
                f"第 {self.watchdog.recovery_count} 次), "
                "丢块/欠载计数已复位")
        except Exception as exc:
            self.status.emit(f"欠载自动恢复异常 (连接保持): {exc}")
            self.log.emit(f"欠载看门狗恢复异常: {exc}")
        finally:
            self._recovery_in_progress = False


class Backend(QObject):
    """State + core-call surface for the Qt window.

    ``state`` mirrors the Tkinter client's variables one-to-one and
    persists through the same config.py file/format.  Secrets
    (server_token / cloud_password / autodl_token) are session-only
    and never gathered into the saved config, as before.
    """

    status = Signal(str)
    log = Signal(str)
    models_changed = Signal(object)
    stats = Signal(object)
    disconnected = Signal(str)
    host_key_confirm = Signal(str, str, str, object, object)

    def __init__(self):
        super().__init__()
        cfg = load_config()
        self.config_data = cfg
        params = clamp_params(cfg.get("params", {}))
        gpu = normalize_gpu_type(cfg.get("gpu_type"))
        saved_url = cfg.get("cloud_package_url", "")
        saved_env = cfg.get("cloud_env_pack_url")
        preset = cloud_mod.normalize_cloud_preset(cfg.get("cloud_preset"))
        defaults = cloud_mod.preset_defaults(preset, gpu)
        self.state = {
            "server_host": str(cfg.get("server_host", "127.0.0.1")),
            "server_port": str(cfg.get("server_port", 8765)),
            "server_token": "",
            "mic_device": str(cfg.get("mic_device", "")),
            "output_device": str(cfg.get("output_device", "")),
            "wasapi_exclusive": bool(cfg.get("wasapi_exclusive", False)),
            "articulation_enabled": bool(cfg.get("articulation_enabled", False)),
            "local_models_dir": str(cfg.get("local_models_dir")
                                    or (app_base_dir().parent / "RVCCloudModels")),
            "cloud_host": str(cfg.get("cloud_host", "")),
            "cloud_port": str(cfg.get("cloud_port", 22)),
            "cloud_user": str(cfg.get("cloud_user", "root")),
            "cloud_password": "",
            "cloud_key_path": str(cfg.get("cloud_key_path", "")),
            "cloud_install_dir": str(cfg.get(
                "cloud_install_dir", cloud_mod.DEFAULT_INSTALL_DIR)),
            "cloud_preset": preset,
            "cloud_package_url": cloud_mod.migrate_package_url(saved_url, gpu),
            "cloud_env_pack_url": cloud_mod.migrate_env_pack_url(saved_env, gpu),
            "gpu_type": gpu,
            "ssh_command": "",
            "autodl_token": "",
            "autodl_endpoint": str(cfg.get("autodl_endpoint", "")),
            "mode": cfg.get("mode") if cfg.get("mode") in ("cloud", "local")
                    else "cloud",
            "local_rvc_root": str(cfg.get("local_rvc_root", "")),
            "esp32_ip": str(cfg.get("esp32_ip", "")),
            "params": params,
        }
        self.package_url_edited = cloud_mod.package_url_is_custom(saved_url)
        self.env_pack_url_edited = cloud_mod.env_pack_url_is_custom(saved_env)
        self.last_cloud_preset = preset
        self.cloud_preset_hint = (defaults["ssh_hint"] + "\n"
                                  + defaults["image_hint"])
        self.client: RVCClient | None = None
        self.tunnel = None
        self.remote_models: list = []
        self.input_devices: list = []
        self.output_devices: list = []
        self.streaming = False
        self.last_inference_ms = None
        self.passthrough_warned = False
        self.audio = AudioEngine(self)
        self.audio.status.connect(self.status)
        self.audio.log.connect(self.log)
        self._workers: list = []

    # -- async plumbing ----------------------------------------------------
    def run_async(self, label, fn, on_done=None, on_error=None):
        self.status.emit(f"{label}…")
        worker = Worker(fn, self)
        self._workers.append(worker)

        def _done(result):
            self._workers.remove(worker)
            self.status.emit(f"{label}完成")
            if on_done:
                on_done(result)

        def _failed(exc):
            self._workers.remove(worker)
            self.status.emit(f"{label}失败: {exc}")
            if on_error:
                on_error(exc)

        worker.succeeded.connect(_done)
        worker.failed.connect(_failed)
        worker.start()
        return worker

    def confirm_host_key(self, hostname, key_name, fingerprint) -> bool:
        event = threading.Event()
        box: dict = {}
        self.host_key_confirm.emit(hostname, key_name, fingerprint,
                                   event, box)
        event.wait(timeout=180)
        return bool(box.get("ok"))

    # -- params / config -----------------------------------------------------
    def current_params(self) -> dict:
        return clamp_params(self.state["params"])

    def current_server_config(self) -> dict:
        return build_server_config(
            self.current_params(), extensions=dict(legacy.EXTENSIONS),
            articulation_enabled=bool(self.state["articulation_enabled"]))

    def gather_config(self) -> dict:
        s = self.state
        return {
            "server_host": s["server_host"],
            "server_port": int(s["server_port"] or 8765),
            "mic_device": s["mic_device"],
            "output_device": s["output_device"],
            "wasapi_exclusive": bool(s["wasapi_exclusive"]),
            "articulation_enabled": bool(s["articulation_enabled"]),
            "local_models_dir": s["local_models_dir"],
            "cloud_host": s["cloud_host"],
            "cloud_port": int(s["cloud_port"] or 22),
            "cloud_user": s["cloud_user"],
            "cloud_key_path": s["cloud_key_path"],
            "cloud_install_dir": s["cloud_install_dir"],
            "cloud_preset": cloud_mod.normalize_cloud_preset(s["cloud_preset"]),
            "cloud_package_url": s["cloud_package_url"].strip(),
            "cloud_env_pack_url": s["cloud_env_pack_url"].strip(),
            "gpu_type": normalize_gpu_type(s["gpu_type"]),
            "tunnel_local_port": int(s["server_port"] or 8765),
            "autodl_endpoint": s["autodl_endpoint"],
            "mode": s.get("mode") if s.get("mode") in ("cloud", "local")
                    else "cloud",
            "local_rvc_root": str(s.get("local_rvc_root", "")),
            "esp32_ip": str(s.get("esp32_ip", "")),
            "params": self.current_params(),
        }

    def save_config_file(self, path=None):
        return save_config(self.gather_config(), path)

    def apply_loaded_config(self, cfg: dict) -> None:
        s = self.state
        s["server_host"] = str(cfg.get("server_host", "127.0.0.1"))
        s["server_port"] = str(cfg.get("server_port", 8765))
        s["mic_device"] = str(cfg.get("mic_device", ""))
        s["output_device"] = str(cfg.get("output_device", ""))
        s["wasapi_exclusive"] = bool(cfg.get("wasapi_exclusive", False))
        s["articulation_enabled"] = bool(cfg.get("articulation_enabled", False))
        s["local_models_dir"] = str(cfg.get("local_models_dir", ""))
        s["cloud_host"] = str(cfg.get("cloud_host", ""))
        s["cloud_port"] = str(cfg.get("cloud_port", 22))
        s["cloud_user"] = str(cfg.get("cloud_user", "root"))
        s["cloud_key_path"] = str(cfg.get("cloud_key_path", ""))
        s["cloud_install_dir"] = str(cfg.get("cloud_install_dir", ""))
        s["cloud_preset"] = cloud_mod.normalize_cloud_preset(
            cfg.get("cloud_preset"))
        s["gpu_type"] = normalize_gpu_type(cfg.get("gpu_type"))
        s["mode"] = cfg.get("mode") if cfg.get("mode") in ("cloud", "local") \
            else "cloud"
        s["local_rvc_root"] = str(cfg.get("local_rvc_root", ""))
        s["esp32_ip"] = str(cfg.get("esp32_ip", ""))
        saved_url = cfg.get("cloud_package_url", "")
        s["cloud_package_url"] = cloud_mod.migrate_package_url(
            saved_url, s["gpu_type"])
        saved_env = cfg.get("cloud_env_pack_url")
        s["cloud_env_pack_url"] = cloud_mod.migrate_env_pack_url(
            saved_env, s["gpu_type"])
        defaults = cloud_mod.preset_defaults(s["cloud_preset"], s["gpu_type"])
        self.cloud_preset_hint = (defaults["ssh_hint"] + "\n"
                                  + defaults["image_hint"])
        self.package_url_edited = cloud_mod.package_url_is_custom(saved_url)
        self.env_pack_url_edited = cloud_mod.env_pack_url_is_custom(saved_env)
        self.last_cloud_preset = s["cloud_preset"]
        s["autodl_endpoint"] = str(cfg.get("autodl_endpoint", ""))
        s["params"] = clamp_params(cfg.get("params", {}))

    # -- devices / models ------------------------------------------------------
    def refresh_devices(self):
        self.input_devices, self.output_devices, error = \
            legacy.list_audio_devices()
        s = self.state
        labels_in = [d["label"] for d in self.input_devices]
        labels_out = [d["label"] for d in self.output_devices]
        if labels_in and s["mic_device"] not in labels_in:
            s["mic_device"] = labels_in[0]
        if labels_out and s["output_device"] not in labels_out:
            s["output_device"] = labels_out[0]
        if error:
            return error
        note = (f"输入设备 {len(self.input_devices)} 个, "
                f"输出设备 {len(self.output_devices)} 个")
        if any("wasapi" in d.get("hostapi", "").lower()
               for d in self.input_devices + self.output_devices):
            note += ("; 优先选 (Windows WASAPI) 版本的设备且不开独占 "
                     "(实测切屏最稳), MME 版可作备选; WASAPI 独占切屏时"
                     "可能断音, DirectSound 版丢块/欠载明显更多")
        return note

    @staticmethod
    def selected_device(devices, label):
        for dev in devices:
            if dev["label"] == label:
                return dev
        return devices[0] if devices else None

    def local_models(self) -> list:
        directory = Path(self.state["local_models_dir"]).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        entries = {}
        for path in sorted(directory.iterdir()):
            if path.is_file() and path.suffix.lower() in (".pth", ".index"):
                entry = entries.setdefault(path.stem, {
                    "name": path.stem, "source": "本地", "size": 0,
                    "state": "本地可用", "files": []})
                entry["size"] += path.stat().st_size
                entry["files"].append(str(path))
        return list(entries.values())

    @staticmethod
    def format_size(size: int) -> str:
        return legacy.RVCLinkApp._format_size(size)

    def import_models(self, paths) -> list:
        directory = Path(self.state["local_models_dir"]).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        copied = []
        for path in paths:
            dest = directory / Path(path).name
            shutil.copy2(path, dest)
            copied.append(dest.name)
        return copied

    def open_models_dir(self):
        directory = Path(self.state["local_models_dir"]).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        if sys.platform.startswith("win"):
            os.startfile(str(directory))  # noqa: S606 - user-chosen dir
        elif sys.platform == "darwin":
            subprocess.Popen(["open", str(directory)])
        else:
            subprocess.Popen(["xdg-open", str(directory)])

    # -- connection ------------------------------------------------------------
    def server_address(self):
        host = self.state["server_host"].strip() or "127.0.0.1"
        try:
            port = int(self.state["server_port"])
        except ValueError:
            raise ClientError(f"端口不合法: {self.state['server_port']!r}")
        return host, port

    def make_client(self) -> RVCClient:
        host, port = self.server_address()
        return RVCClient(
            host, port, token=self.state["server_token"],
            on_audio=self.audio.on_audio_out,
            on_stats=lambda meta: self.stats.emit(meta),
            on_models=lambda models: self.models_changed.emit(models),
            on_error=lambda meta: self.status.emit(
                f"服务端错误: {meta.get('message', '')}"),
            on_disconnect=lambda reason: self.disconnected.emit(reason),
        )

    def ensure_client(self) -> RVCClient:
        host, port = self.server_address()
        if (self.client is not None and self.client.connected
                and self.client.host == host and self.client.port == port
                and self.client.token == self.state["server_token"]):
            return self.client
        if self.client is not None:
            self.client.disconnect()
        client = self.make_client()
        client.connect()
        self.client = client
        client.send_config(self.current_server_config())
        self.models_changed.emit(client.models)
        return client

    def tunnel_active(self) -> bool:
        return self.tunnel is not None and self.tunnel.active

    # -- SSH / cloud -------------------------------------------------------------
    def autofill_ssh_from_command(self):
        s = self.state
        if s["cloud_host"].strip() or not s["ssh_command"].strip():
            return
        try:
            parsed = parse_ssh_command(s["ssh_command"].strip())
        except ValueError:
            return
        self.apply_parsed_ssh(parsed)
        self.log.emit(f"已自动识别登录指令: {s['cloud_user']}"
                      f"@{parsed['host']}:{s['cloud_port']}")

    def apply_parsed_ssh(self, parsed: dict):
        s = self.state
        s["cloud_host"] = parsed["host"]
        if parsed.get("port"):
            s["cloud_port"] = str(parsed["port"])
        if parsed.get("user"):
            s["cloud_user"] = parsed["user"]
        if parsed.get("key_path"):
            s["cloud_key_path"] = parsed["key_path"]

    def cloud_kwargs(self) -> dict:
        self.autofill_ssh_from_command()
        s = self.state
        try:
            port = int(s["cloud_port"] or 22)
        except ValueError:
            raise cloud_mod.CloudError(f"SSH 端口不合法: {s['cloud_port']!r}")
        return {
            "host": s["cloud_host"].strip(),
            "port": port,
            "user": s["cloud_user"].strip() or "root",
            "password": s["cloud_password"],
            "key_path": s["cloud_key_path"].strip(),
            "confirm_host_key": self.confirm_host_key,
        }

    @staticmethod
    def ssh_missing(kwargs: dict) -> str:
        missing = []
        if not kwargs.get("host"):
            missing.append("SSH 地址 (或在「登录指令」里粘贴完整的 ssh 登录指令)")
        if not kwargs.get("password") and not kwargs.get("key_path"):
            missing.append("密码或私钥路径 (二选一)")
        return "、".join(missing)

    def gpu_package_info(self) -> str:
        try:
            package = cloud_mod.package_from_url(
                self.state["cloud_package_url"].strip(),
                self.state["gpu_type"])
        except cloud_mod.CloudError as exc:
            return f"RVC 包链接配置有误: {exc}"
        return (f"一键部署将在服务器上下载 RVC 包 {package['filename']}"
                " 并解压到远程工作目录 (断点续传, 自动识别 RVC 根目录)。")

    def on_gpu_type_changed(self):
        s = self.state
        if not self.package_url_edited:
            s["cloud_package_url"] = cloud_mod.package_for_gpu_type(
                s["gpu_type"])["url"]
        if not self.env_pack_url_edited:
            s["cloud_env_pack_url"] = cloud_mod.env_pack_url_for_gpu_type(
                s["gpu_type"])

    def apply_cloud_preset(self, preset: str) -> dict:
        s = self.state
        current = {
            "cloud_host": s["cloud_host"], "cloud_port": s["cloud_port"],
            "cloud_user": s["cloud_user"],
            "cloud_password": s["cloud_password"],
            "cloud_key_path": s["cloud_key_path"],
            "ssh_command": s["ssh_command"],
            "cloud_install_dir": s["cloud_install_dir"],
            "cloud_package_url": s["cloud_package_url"],
            "cloud_env_pack_url": s["cloud_env_pack_url"],
        }
        url_edited = bool(self.package_url_edited
                          and cloud_mod.package_url_is_custom(
                              current["cloud_package_url"]))
        env_edited = bool(self.env_pack_url_edited
                          and cloud_mod.env_pack_url_is_custom(
                              current["cloud_env_pack_url"]))
        merged = cloud_mod.apply_preset_to_fields(
            current, preset, s["gpu_type"],
            previous_preset=self.last_cloud_preset,
            package_url_edited=url_edited, env_pack_url_edited=env_edited)
        for key in ("cloud_host", "cloud_port", "cloud_user",
                    "cloud_password", "cloud_key_path", "ssh_command",
                    "cloud_install_dir", "cloud_package_url",
                    "cloud_env_pack_url"):
            s[key] = merged[key]
        s["cloud_preset"] = merged["preset"]
        self.cloud_preset_hint = merged["ssh_hint"] + "\n" + merged["image_hint"]
        self.last_cloud_preset = merged["preset"]
        self.package_url_edited = url_edited
        self.env_pack_url_edited = env_edited
        return merged

    def shutdown(self):
        self.audio.stop()
        if self.client is not None:
            self.client.disconnect()
            self.client = None
        if self.tunnel is not None:
            self.tunnel.stop()
            self.tunnel = None

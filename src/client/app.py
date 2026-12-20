"""RVCLink desktop client (Tkinter, clean-room rebuild).

Pages: 变声 / 参数 (基础 · RVC参数 · 流式高级） / 云端.
Dark background with a pink accent, left-hand navigation.

Run from the ``src`` directory::

    python -m client.app
    python -m client.app --smoke-test   # headless self-check (xvfb-run)

Optional dependencies degrade gracefully: without ``sounddevice`` the
client still connects, tests, uploads and configures; without
``paramiko`` the 云端 page explains what to install instead of crashing.
Secrets （密码 / AutoDL Token / 服务令牌 / 私钥内容） are session-only and
are never written to the config file — see ``client/config.py``.
"""

from __future__ import annotations

import argparse
import os
import queue
import shutil
import subprocess
import sys
import threading
import time
from pathlib import Path

import tkinter as tk
from tkinter import filedialog, messagebox, ttk

import customtkinter as ctk

try:
    import numpy as np
except ImportError:  # numpy ships with the client requirements
    np = None  # type: ignore[assignment]

try:
    import sounddevice as sd
except ImportError:
    sd = None  # type: ignore[assignment]

try:
    import soxr  # optional high-quality resampler
except ImportError:
    soxr = None  # type: ignore[assignment]

if __package__ in (None, ""):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from client import cloud as cloud_mod
    from client.config import (
        F0_METHODS, GPU_TYPES, PARAM_DEFS, PRESET_NAMES,
        WIRE_INPUT_SAMPLE_RATE, WIRE_OUTPUT_SAMPLE_RATE, apply_preset,
        build_server_config, clamp_params, default_config_path,
        load_config, normalize_gpu_type, preset_for_latency, save_config,
    )
    from client.protocol_client import ClientError, RVCClient, test_tcp_connection
    from client.ssh_parse import parse_ssh_command
else:
    from . import cloud as cloud_mod
    from .config import (
        F0_METHODS, GPU_TYPES, PARAM_DEFS, PRESET_NAMES,
        WIRE_INPUT_SAMPLE_RATE, WIRE_OUTPUT_SAMPLE_RATE, apply_preset,
        build_server_config, clamp_params, default_config_path,
        load_config, normalize_gpu_type, preset_for_latency, save_config,
    )
    from .protocol_client import ClientError, RVCClient, test_tcp_connection
    from .ssh_parse import parse_ssh_command

# ---------------------------------------------------------------------------
# Extension hook (reserved, intentionally empty)
# ---------------------------------------------------------------------------
# 咬字 (articulation) is implemented natively: the 变声页 records the
# dry voice locally, uploads it to the cloud RVC root, and the
# persisted checkbox rides CONFIG["articulation_enabled"].  This
# registry remains for other future extensions.
EXTENSIONS: dict = {}


def register_extension(name: str, settings: dict) -> None:
    """Reserved extension entry point. Currently unused by design."""
    EXTENSIONS[name] = dict(settings)


# ---------------------------------------------------------------------------
# Theme
# ---------------------------------------------------------------------------
# Design tokens: (light, dark) tuples understood by CustomTkinter.
C_BG = ("#eceef5", "#0c0d18")
C_NAV = ("#ffffff", "#121222")
C_CARD = ("#ffffff", "#1a1b2e")
C_CARD2 = ("#f3f4fa", "#22233c")
C_INPUT = ("#eef0f7", "#262741")
C_BORDER = ("#d8dbe8", "#32334f")
C_TEXT = ("#191a2b", "#f2f2f8")
C_MUTED = ("#6b6f86", "#9a9cb4")
C_PINK = "#f24d8d"
C_PINK_HOVER = "#ff6fa5"
C_PINK_SOFT = ("#ffe3ee", "#3a2033")
BG = C_BG[1]; PANEL = C_CARD[1]; PANEL_ALT = C_CARD2[1]
FG = C_TEXT; MUTED = C_MUTED; PINK = C_PINK; PINK_DARK = "#d63d7e"
PINK_HOVER = C_PINK_HOVER; BORDER = C_BORDER[1]
AMBER = "#f5a623"; RED = "#f0564f"; GREEN = "#35c26e"
FONT = ("Microsoft YaHei UI", 12)
FONT_BOLD = ("Microsoft YaHei UI", 12, "bold")
APP_VERSION = "2.0"
SAMPLE_RATE = 48000  # device-rate fallback only; wire rates below
# Mic audio crosses the SSH tunnel at 16 kHz (HuBERT input rate) and
# converted audio returns at 24 kHz: 32+48 KB/s instead of 96+96,
# easing paramiko encryption/GIL contention that spiked RTT to
# 650-2236 ms under game load (2026-12-16).  See config.py.
WIRE_IN_RATE = WIRE_INPUT_SAMPLE_RATE
WIRE_OUT_RATE = WIRE_OUTPUT_SAMPLE_RATE



# Host-API preference: on Windows the same physical device appears
# once per host API.  MME (the 2026-12-15 real-device setup) has
# large buffers and drops out on alt-tab; WASAPI is far better.
# Sorting is stable, so enumeration order is kept within one API and
# every entry keeps its real device index for selection/opening.
_HOSTAPI_RANK = (
    ("wasapi", 0),
    ("asio", 1),
    ("wdm-ks", 2),
    ("core audio", 2),
    ("alsa", 2),
    ("pulse", 2),
    ("jack", 2),
    ("directsound", 3),
    ("mme", 4),
)


def hostapi_rank(api_name: str) -> int:
    lowered = str(api_name or "").lower()
    for needle, rank in _HOSTAPI_RANK:
        if needle in lowered:
            return rank
    return 3


def sort_devices(devices: list) -> list:
    """Prefer WASAPI entries over MME/DirectSound (stable sort)."""
    return sorted(devices, key=lambda d: hostapi_rank(d.get("hostapi", "")))


def raise_process_priority() -> bool:
    """Best-effort ABOVE_NORMAL priority on Windows (alt-tab dropouts).

    No-op elsewhere; never raises.  Returns True when applied.
    """
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        kernel32 = ctypes.windll.kernel32  # type: ignore[attr-defined]
        handle = kernel32.GetCurrentProcess()
        # ABOVE_NORMAL_PRIORITY_CLASS = 0x00008000
        return bool(kernel32.SetPriorityClass(handle, 0x00008000))
    except Exception:
        return False


def set_mmcss_pro_audio() -> bool:
    """Best-effort MMCSS "Pro Audio" characteristic for this thread.

    Windows-only; call from the audio send/receiver threads so game
    load / alt-tab scheduling is less likely to starve them.  Never
    raises; returns True when applied.
    """
    if not sys.platform.startswith("win"):
        return False
    try:
        import ctypes
        avrt = ctypes.windll.avrt  # type: ignore[attr-defined]
        task_index = ctypes.c_ulong(0)
        handle = avrt.AvSetMmThreadCharacteristicsW(
            "Pro Audio", ctypes.byref(task_index))
        return bool(handle)
    except Exception:
        return False


# Underrun concealment: hard silence padding clicks.  Decay the last
# played sample exponentially to zero, then fade in ~5 ms when data
# resumes, so a network/alt-tab hiccup is a soft dip, not a crackle.
UNDERRUN_FADE_MS = 5.0


def decay_tail_pcm(last_sample: int, frames: int,
                   sample_rate: int) -> bytes:
    """Mono int16 tail decaying from ``last_sample`` to ~zero."""
    if frames <= 0 or sample_rate <= 0 or np is None:
        return b"\x00\x00" * max(0, frames)
    t = np.arange(1, frames + 1, dtype=np.float64) / sample_rate
    tau = UNDERRUN_FADE_MS / 1000.0
    values = float(last_sample) * np.exp(-t / tau)
    return np.clip(values, -32768, 32767).astype("<i2").tobytes()


def fade_in_pcm(pcm: bytes, sample_rate: int,
                fade_ms: float = UNDERRUN_FADE_MS) -> bytes:
    """Ramp the first ``fade_ms`` of mono int16 PCM from 0 to full."""
    if not pcm or sample_rate <= 0 or np is None:
        return pcm
    samples = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2],
                            dtype="<i2").astype(np.float32)
    fade_len = min(samples.size, int(sample_rate * fade_ms / 1000.0))
    if fade_len > 1:
        samples[:fade_len] *= np.linspace(
            0.0, 1.0, fade_len, endpoint=False, dtype=np.float32)
    return np.clip(samples, -32768, 32767).astype("<i2").tobytes()


def list_audio_devices():
    """Return (inputs, outputs, error). Devices are dicts with index/name."""
    if sd is None:
        return [], [], ("未安装 sounddevice, 无法枚举音频设备。"
                        "请执行 pip install sounddevice 后重启客户端。")
    try:
        devices = sd.query_devices()
        hostapis = sd.query_hostapis()
    except Exception as exc:
        return [], [], f"音频设备枚举失败: {exc}"
    inputs, outputs = [], []
    for index, dev in enumerate(devices):
        api = ""
        try:
            api = hostapis[dev["hostapi"]]["name"]
        except Exception:
            pass
        entry = {
            "index": index,
            "name": dev["name"],
            "hostapi": api,
            "default_samplerate": int(dev.get("default_samplerate") or SAMPLE_RATE),
            "label": f"[{index}] {dev['name']} ({api})" if api else f"[{index}] {dev['name']}",
        }
        if dev.get("max_input_channels", 0) > 0:
            inputs.append(entry)
        if dev.get("max_output_channels", 0) > 0:
            outputs.append(entry)
    return sort_devices(inputs), sort_devices(outputs), ""


def resample_int16(pcm: bytes, src_rate: int, dst_rate: int) -> bytes:
    """Resample mono int16 PCM (soxr if available, else linear interp)."""
    if src_rate == dst_rate or not pcm or np is None:
        return pcm
    samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
    if soxr is not None:
        out = soxr.resample(samples, src_rate, dst_rate)
    else:
        out_len = max(1, int(round(len(samples) * dst_rate / src_rate)))
        out = np.interp(
            np.linspace(0, len(samples) - 1, out_len),
            np.arange(len(samples)), samples,
        )
    return (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


def audio_out_rate(meta: dict, fallback: int = SAMPLE_RATE) -> int:
    """Sample rate of an AUDIO_OUT payload from its meta.

    New servers return 24 kHz and say so in ``sample_rate``; old
    servers return at the input rate and also report it.  Missing /
    garbage values fall back to 48 kHz (pre-wire-reduction behavior).
    """
    try:
        rate = int((meta or {}).get("sample_rate") or 0)
    except (TypeError, ValueError):
        rate = 0
    return rate if 8000 <= rate <= 192000 else fallback


# Playback jitter-buffer targets.  The old 2 s cap let latency balloon
# to ~2 s on real devices (buffer 1906 ms in the 2026-12-15 report):
# once audio is that stale it is worthless for conversation, so drop
# oldest down to the target instead of playing it late.
PLAYBACK_TARGET_MS = 300
PLAYBACK_MAX_MS = 600
SEND_QUEUE_MAX_BLOCKS = 8
# 2048 frames (~43 ms at 48 kHz): half the callbacks of 1024 under
# game load / alt-tab scheduling, still small vs the 300+ ms jitter
# buffer, so added latency is negligible.
OUTPUT_BLOCKSIZE = 2048


def trim_playback_buffer(buffer: bytearray, sample_rate: int,
                         target_ms: int = PLAYBACK_TARGET_MS,
                         max_ms: int = PLAYBACK_MAX_MS) -> int:
    """Drop oldest playback audio when buffered latency is too high.

    Mono int16: 2 bytes per sample.  Returns bytes dropped (0 when
    within ``max_ms``).  Dropping is sample-aligned.
    """
    if sample_rate <= 0:
        return 0
    max_bytes = int(sample_rate * max_ms / 1000) * 2
    if len(buffer) <= max_bytes:
        return 0
    target_bytes = int(sample_rate * target_ms / 1000) * 2
    # target_bytes is even, so the remainder stays sample-aligned
    # even if the buffer somehow held an odd byte count.
    drop = len(buffer) - target_bytes
    if drop <= 0:
        return 0
    del buffer[:drop]
    return drop


def put_drop_oldest(send_queue: "queue.Queue", item) -> int:
    """Enqueue ``item``, dropping the oldest queued block if full.

    Stale microphone audio must never accumulate: a late block only
    adds latency.  Returns how many blocks were dropped.
    """
    dropped = 0
    while True:
        try:
            send_queue.put_nowait(item)
            return dropped
        except queue.Full:
            try:
                send_queue.get_nowait()
                dropped += 1
            except queue.Empty:  # consumer drained it meanwhile
                continue


# ---------------------------------------------------------------------------
# 咬字干声 recording helpers (pure, unit-tested)
# ---------------------------------------------------------------------------
ARTICULATION_RECORD_SECONDS = 5.0
ARTICULATION_QUIET_PEAK_DBFS = -40.0


def pcm16_peak_dbfs(pcm: bytes) -> float:
    """Peak level of mono int16 PCM in dBFS (-120 for silence)."""
    import math
    if np is not None:
        samples = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2],
                                dtype="<i2")
        peak = int(np.max(np.abs(samples.astype(np.int32)))) \
            if samples.size else 0
    else:  # pragma: no cover - numpy ships with the client
        import struct
        count = len(pcm) // 2
        peak = max((abs(v) for v in struct.unpack(f"<{count}h", pcm[:count * 2])),
                   default=0)
    if peak <= 0:
        return -120.0
    return 20.0 * math.log10(peak / 32768.0)


def write_wav_pcm16(path, pcm: bytes, sample_rate: int) -> Path:
    """Write mono int16 PCM as a WAV file; returns the path."""
    import wave
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    with wave.open(str(path), "wb") as wav:
        wav.setnchannels(1)
        wav.setsampwidth(2)
        wav.setframerate(int(sample_rate))
        wav.writeframes(pcm[:len(pcm) - len(pcm) % 2])
    return path


def streaming_input_blocksize(rate: int, sample_length: float) -> int:
    """Mic blocksize used by the streaming （变声） input stream.

    Recording must open with the same parameters: the ASIOVADPRO
    WASAPI device streams fine with this large block but rejects a
    small 1024-frame block with PaErrorCode -9999 (WdmSyncIoctl
    DeviceIoControl, 2026-12-16).
    """
    block = int(rate * float(sample_length))
    return max(512, min(block, int(rate)))


def record_stream_candidates(mic: dict, devices: list,
                             sample_length: float,
                             default_index=None) -> list:
    """Ordered record-stream attempts (pure, unit-tested).

    1. selected device at its default sample rate (same params as
       streaming), 2. selected device at 48000 Hz, 3. same-name MME
       device, 4. system default input.  Duplicates removed.
    """
    candidates = []

    def _add(dev, rate, note):
        if dev is None or not rate:
            return
        key = (dev.get("index"), int(rate))
        if any((c["index"], c["samplerate"]) == key for c in candidates):
            return
        candidates.append({
            "index": dev.get("index"),
            "label": dev.get("label") or dev.get("name") or "默认输入",
            "name": dev.get("name", ""),
            "hostapi": dev.get("hostapi", ""),
            "samplerate": int(rate),
            "blocksize": streaming_input_blocksize(int(rate),
                                                   sample_length),
            "note": note,
        })

    _add(mic, mic.get("default_samplerate") or SAMPLE_RATE, "选中设备")
    _add(mic, SAMPLE_RATE, "选中设备 48000Hz")
    for dev in devices or []:
        if (dev.get("name") == mic.get("name")
                and "MME" in str(dev.get("hostapi", "")).upper()
                and dev.get("index") != mic.get("index")):
            _add(dev, dev.get("default_samplerate") or SAMPLE_RATE,
                 "同名 MME 设备")
            break
    if default_index is not None:
        default_dev = next(
            (d for d in devices or []
             if d.get("index") == default_index), None)
        if default_dev is None:
            default_dev = {"index": default_index, "name": "系统默认输入",
                           "label": "系统默认输入", "hostapi": "",
                           "default_samplerate": SAMPLE_RATE}
        _add(default_dev,
             default_dev.get("default_samplerate") or SAMPLE_RATE,
             "系统默认输入")
    return candidates


def open_record_stream(sd_module, candidates: list, callback,
                       wasapi_exclusive: bool = False):
    """Try each candidate; return (stream, candidate, errors).

    Stream params mirror the streaming input stream (mono int16,
    streaming blocksize, no latency override, WASAPI-exclusive
    extra_settings only for WASAPI devices).  Raises the last error
    if every candidate fails.
    """
    errors = []
    for cand in candidates:
        extra = None
        if (wasapi_exclusive
                and "WASAPI" in str(cand.get("hostapi", "")).upper()
                and hasattr(sd_module, "WasapiSettings")):
            extra = sd_module.WasapiSettings(exclusive=True)
        stream = None
        try:
            stream = sd_module.RawInputStream(
                samplerate=cand["samplerate"],
                blocksize=cand["blocksize"], device=cand["index"],
                channels=1, dtype="int16", callback=callback,
                extra_settings=extra)
            stream.start()
            return stream, cand, errors
        except Exception as exc:  # noqa: BLE001 - try next candidate
            errors.append(f"{cand['note']} {cand['label']} "
                          f"{cand['samplerate']}Hz: {exc}")
            if stream is not None:
                try:
                    stream.close()
                except Exception:
                    pass
    raise RuntimeError("所有录制设备尝试均失败:\n" + "\n".join(errors))


class RollingCounter:
    """Timestamped event counter over a rolling window (60 s).

    Cumulative drop/underrun totals never return to zero, which
    reads as "still broken" minutes after a stable recovery
    (2026-12-15: 8/5 stuck after minutes of clean background
    gaming).  The latency panel shows both totals and the last
    minute's rate.  Thread-safe: noted from audio/receiver
    threads, read from the UI thread.
    """

    def __init__(self, window_sec: float = 60.0):
        self.window_sec = window_sec
        self._lock = threading.Lock()
        self._times: list = []

    def add(self, now: float, count: int = 1) -> None:
        if count <= 0:
            return
        with self._lock:
            self._times.extend([now] * count)
            self._prune(now)

    def count(self, now: float) -> int:
        with self._lock:
            self._prune(now)
            return len(self._times)

    def reset(self) -> None:
        with self._lock:
            self._times = []

    def _prune(self, now: float) -> None:
        cutoff = now - self.window_sec
        self._times = [t for t in self._times if t > cutoff]


PLAYBACK_PRIME_MS = 250
# Re-priming is deliberately much less aggressive than initial
# priming: a brief mid-stream silence followed by a 250 ms refill
# wait was itself heard as a dropout (2026-12-15 report: sudden
# silence + latency jump after long running).  Only a full second
# of empty buffer re-primes, and then only to 150 ms.
REPRIME_MS = 150
REPRIME_EMPTY_MS = 1000
PRIME_TIMEOUT_SEC = 2.0


class PlaybackGate:
    """Priming gate for the playback jitter buffer.

    After stream start the output callback emits silence -- not
    counted as underrun -- until ~250 ms is buffered, so playback
    starts from a cushion instead of stuttering through the first
    blocks.  Mid-stream, only a buffer empty for >1 s re-primes,
    and then only to 150 ms: shorter gaps just play through with
    underrun fade, because the refill wait itself sounds like a
    dropout.  A timeout prevents silence forever if audio trickles
    in below the prime level (e.g. very large sample_length).
    """

    def __init__(self, prime_ms: int = PLAYBACK_PRIME_MS,
                 reprime_ms: int = REPRIME_MS,
                 reprime_empty_ms: int = REPRIME_EMPTY_MS,
                 prime_timeout_sec: float = PRIME_TIMEOUT_SEC):
        self.prime_ms = prime_ms
        self.reprime_ms = reprime_ms
        self.reprime_empty_sec = reprime_empty_ms / 1000.0
        self.prime_timeout_sec = prime_timeout_sec
        self.reset()

    def reset(self) -> None:
        self.primed = False
        self._prime_target_ms = self.prime_ms
        self._prime_since = None
        self._empty_since = None

    def decide(self, buffered_bytes: int, sample_rate: int,
               now: float) -> bool:
        """True: consume from buffer.  False: emit silence."""
        buffered_ms = (buffered_bytes / 2 / sample_rate * 1000.0
                       if sample_rate > 0 else 0.0)
        if not self.primed:
            if self._prime_since is None:
                self._prime_since = now
            if buffered_ms >= self._prime_target_ms or (
                    buffered_ms > 0
                    and now - self._prime_since >= self.prime_timeout_sec):
                self.primed = True
                self._prime_since = None
                self._empty_since = None
                return True
            return False
        if buffered_bytes <= 0:
            if self._empty_since is None:
                self._empty_since = now
            elif now - self._empty_since >= self.reprime_empty_sec:
                self.primed = False
                self._prime_target_ms = self.reprime_ms
                self._prime_since = now
                self._empty_since = None
            return False
        self._empty_since = None
        return True


class AdaptiveJitterBuffer:
    """Step the playback target up under frequent underruns.

    DirectSound/MME on the real device underran hundreds of times
    at a 300 ms target; a larger cushion trades a little latency
    for continuity.  >5 underruns in 10 s steps 300->400->500 ms;
    60 s without underruns steps back down.  Thread-safe: noted
    from the output callback, read from the receiver thread.

    Block-aware: audio arrives in sample_length bursts (260 ms
    with the 本地同款 preset), so the trim ceiling must leave
    headroom for a whole burst on top of the target -- otherwise
    every normal burst arrival crosses the ceiling, gets trimmed
    to target, and counts as drops (buffer read 667 ms with
    drops ticking up on the real device).  Effective target is
    at least one block; ceiling is target + max(300 ms, 1.5
    blocks), always >= target + block.
    """

    TARGETS_MS = (300, 400, 500)
    WINDOW_SEC = 10.0
    THRESHOLD = 5
    CLEAN_SEC = 60.0

    def __init__(self):
        self._lock = threading.Lock()
        self.reset()

    def reset(self) -> None:
        with self._lock:
            self._index = 0
            self._underrun_times = []
            self._last_underrun_at = None
            self._block_ms = 0

    def set_block_ms(self, block_ms: float) -> None:
        """Record the arrival block duration (sample_length)."""
        with self._lock:
            self._block_ms = max(0, int(round(block_ms)))

    @property
    def target_ms(self) -> int:
        with self._lock:
            return max(self.TARGETS_MS[self._index], self._block_ms)

    @property
    def max_ms(self) -> int:
        with self._lock:
            target = max(self.TARGETS_MS[self._index], self._block_ms)
            headroom = max(300, int(self._block_ms * 1.5))
            return target + headroom

    def note_underrun(self, now: float) -> None:
        with self._lock:
            self._last_underrun_at = now
            self._underrun_times = [
                t for t in self._underrun_times
                if now - t <= self.WINDOW_SEC]
            self._underrun_times.append(now)
            if (len(self._underrun_times) > self.THRESHOLD
                    and self._index < len(self.TARGETS_MS) - 1):
                self._index += 1
                self._underrun_times = []

    def step_up(self, now: float) -> int:
        """Raise the target one step now; return the new target ms.

        Used by the watchdog "adapt" action: a drop/underrun burst
        with a non-empty buffer needs a bigger cushion, not a
        buffer clear (clearing mid-speech is itself a cutout).
        """
        with self._lock:
            if self._index < len(self.TARGETS_MS) - 1:
                self._index += 1
            self._underrun_times = []
            self._last_underrun_at = now
            return max(self.TARGETS_MS[self._index], self._block_ms)

    def poll(self, now: float) -> None:
        """Step back down after a clean minute (call periodically)."""
        with self._lock:
            if (self._index > 0 and self._last_underrun_at is not None
                    and now - self._last_underrun_at >= self.CLEAN_SEC):
                self._index -= 1
                # Require another clean minute for the next step.
                self._last_underrun_at = now



class UnderrunWatchdog:
    """Detect fatal underrun/stall states and decide auto-recovery.

    Real-device failure (2026-12-15): window switching / system
    scheduling makes drops+underruns climb, then output goes silent
    until the user stops and restarts voice changing -- fatal when
    the client sits minimized in the background during a game.
    Stop/start fixing it means the session itself is fine; only the
    local audio stream/buffer state is wedged.  This watchdog spots
    the wedged state so the app can resync in place.

    Pure logic, fake-clock testable.  ``tick`` returns None,
    "adapt", "soft" or "hard".  Triggers:

    - underruns+drops increase >= 30 within a 5 s window, or
    - playback buffer empty continuously >= 1.5 s after audio has
      flowed, or
    - no AUDIO_OUT for >= 3 s while mic blocks are being sent, or
    - ping RTT > 300 ms while streaming (2026-12-16: gaming made
      tunnel RTT spike 37 -> 650/1057 ms, draining the buffer;
      inference stayed ~21 ms, so it is network/tunnel jitter,
      not the server).  RTT spike is adapt-only: step the jitter
      target up early, before the buffer empties.

    Recovery grading (2026-12-15 game/alt-tab report): a burst
    while the buffer is NOT empty is "adapt" only -- raise the
    jitter target one step and reset counters, without clearing
    the buffer.  Clearing a healthy/full buffer mid-speech caused
    the very cutout the watchdog exists to prevent, then latency
    ballooned.  Empty/stall (or burst with an empty buffer) is
    "soft": clear buffers, re-prime, reset counters -- the buffer
    is empty anyway, so no added cutout.

    Cooldown 10 s between any actions.  Escalation counts only
    soft/hard: another soft trigger within 60 s of a soft/hard
    recovery goes "hard" (restart input/output streams, keep
    connection/model); adapt never escalates.  120 s without a
    soft/hard recovery resets escalation back to soft.
    """

    BURST_WINDOW_SEC = 5.0
    BURST_THRESHOLD = 30
    RTT_SPIKE_MS = 300.0
    EMPTY_SEC = 1.5
    STALL_SEC = 3.0
    COOLDOWN_SEC = 10.0
    ESCALATE_WINDOW_SEC = 60.0
    CLEAN_RESET_SEC = 120.0

    def __init__(self):
        self.recovery_count = 0
        self.adapt_count = 0
        self.reset()

    def reset(self) -> None:
        """Full reset (stream start): history, cooldown, escalation."""
        self._samples = []          # (now, underruns+drops)
        self._empty_since = None
        self._last_trigger_at = None    # any action (cooldown)
        self._last_recovery_at = None   # soft/hard only (escalation)
        self._last_action = None        # last soft/hard action
        self.last_trigger_reason = None  # "burst"/"rtt"/"empty"/"stall"
        self.recovery_count = 0
        self.adapt_count = 0

    def tick(self, now: float, underruns_total: int, dropped_total: int,
             buffer_ms: float, last_audio_out_age_s,
             streaming: bool, last_mic_send_age_s=None, rtt_ms=None):
        if not streaming:
            # Idle: forget transient state so a later start is not
            # judged against stale counters/windows.
            self._samples = []
            self._empty_since = None
            return None
        # 120 s without a recovery: escalation resets to soft.
        if (self._last_recovery_at is not None
                and now - self._last_recovery_at >= self.CLEAN_RESET_SEC):
            self._last_action = None
        bad_total = int(underruns_total) + int(dropped_total)
        if self._samples and bad_total < self._samples[-1][1]:
            self._samples = []      # counters were reset externally
        self._samples.append((now, bad_total))
        self._samples = [(t, v) for t, v in self._samples
                         if now - t <= self.BURST_WINDOW_SEC]
        burst = bad_total - self._samples[0][1] >= self.BURST_THRESHOLD
        # Buffer-empty: only after audio has flowed at least once
        # (age is not None); initial priming is not an abnormality.
        if buffer_ms <= 0 and last_audio_out_age_s is not None:
            if self._empty_since is None:
                self._empty_since = now
        else:
            self._empty_since = None
        empty = (self._empty_since is not None
                 and now - self._empty_since >= self.EMPTY_SEC)
        stall = (last_audio_out_age_s is not None
                 and last_audio_out_age_s >= self.STALL_SEC
                 and last_mic_send_age_s is not None
                 and last_mic_send_age_s <= 1.0)
        rtt_spike = rtt_ms is not None and rtt_ms > self.RTT_SPIKE_MS
        if not (burst or empty or stall or rtt_spike):
            return None
        if (self._last_trigger_at is not None
                and now - self._last_trigger_at < self.COOLDOWN_SEC):
            return None
        # Burst / RTT spike with audio still buffered: adapt only.
        # The stream is alive; clearing it would manufacture a
        # cutout.  An RTT spike with an already-empty buffer falls
        # through to empty/stall handling below instead of masking
        # a wedged stream with a buffer-target bump.
        if (burst or rtt_spike) and not empty and not stall \
                and buffer_ms > 0:
            self._last_trigger_at = now
            self.adapt_count += 1
            self.last_trigger_reason = "burst" if burst else "rtt"
            self._samples = []
            self._empty_since = None
            return "adapt"
        if rtt_spike and not (burst or empty or stall):
            # RTT spike but buffer already empty and empty/stall
            # timers have not matured yet: wait for them rather
            # than soft-resyncing on RTT alone.
            return None
        if (self._last_recovery_at is not None
                and now - self._last_recovery_at
                <= self.ESCALATE_WINDOW_SEC
                and self._last_action is not None):
            action = "hard"
        else:
            action = "soft"
        self._last_trigger_at = now
        self._last_recovery_at = now
        self._last_action = action
        self.last_trigger_reason = "stall" if stall else "empty"
        self.recovery_count += 1
        # Counters reset by the recovery; start judging afresh.
        self._samples = []
        self._empty_since = None
        return action


class _TabAdapter:
    """ttk.Notebook-like tabs()/select() over CTkTabview (smoke test)."""
    def __init__(self, tabview, names):
        self._tabview=tabview; self._names=names
    def tabs(self):
        return list(self._names)
    def select(self, index):
        self._tabview.set(self._names[index])


class RVCLinkApp(ctk.CTk):
    def __init__(self):
        super().__init__()
        self.title("RVC Cloud — 云端实时变声")
        self.geometry("1340x880")
        self.minsize(1080, 700)
        self.configure(fg_color=C_BG)

        self.config_data = load_config()
        self.ui_queue: "queue.Queue[tuple]" = queue.Queue()
        self.client: RVCClient | None = None
        self.tunnel: cloud_mod.SSHTunnel | None = None
        self.remote_models: list = []
        self.model_rows: dict = {}
        self.input_devices: list = []
        self.output_devices: list = []
        self.streaming = False
        self.audio_active = False
        self._ping_inflight = False
        self._debounce_id = None
        self._audio_seq = 0
        # Items are (raw_pcm, in_rate): resampling happens in the
        # send loop, never in the PortAudio input callback.
        self._send_queue: "queue.Queue[tuple]" = queue.Queue(
            maxsize=SEND_QUEUE_MAX_BLOCKS)
        self._send_thread: threading.Thread | None = None
        self._in_stream = None
        self._out_stream = None
        self._out_buffer = bytearray()
        self._out_lock = threading.Lock()
        self._out_rate = SAMPLE_RATE
        self.dropped_blocks = 0
        self.underruns = 0
        self._recent_drops = RollingCounter(60.0)
        self._recent_underruns = RollingCounter(60.0)
        self._mmcss_receiver_done = False
        self._last_out_sample = 0
        self._underrun_active = False
        self._audio_started_at = 0.0
        self._playback_gate = PlaybackGate()
        self._jitter = AdaptiveJitterBuffer()
        self._watchdog = UnderrunWatchdog()
        self._last_audio_out_at = None
        self._last_mic_send_at = None
        self._recovery_in_progress = False
        self._hard_retry_at = None
        self._audio_generation = 0
        self.last_inference_ms: float | None = None
        self._passthrough_warned = False
        self._articulation_recording = False
        self._latency_value_labels: dict = {}

        self._init_vars()
        self._init_styles()
        self._build_layout()
        self.refresh_devices(silent=True)
        self.refresh_model_list()
        self.protocol("WM_DELETE_WINDOW", self.on_close)
        self.after(100, self._poll_ui_queue)
        self.after(2000, self._ping_tick)
        self.after(500, self._watchdog_tick)

    # ------------------------------------------------------------------ vars
    def _init_vars(self) -> None:
        cfg = self.config_data
        self.server_host = tk.StringVar(value=str(cfg.get("server_host", "127.0.0.1")))
        self.server_port = tk.StringVar(value=str(cfg.get("server_port", 8765)))
        self.server_token = tk.StringVar(value="")  # session-only secret
        self.mic_choice = tk.StringVar(value=str(cfg.get("mic_device", "")))
        self.output_choice = tk.StringVar(value=str(cfg.get("output_device", "")))
        self.wasapi_exclusive = tk.BooleanVar(value=bool(cfg.get("wasapi_exclusive", False)))
        self.articulation_enabled = tk.BooleanVar(
            value=bool(cfg.get("articulation_enabled", False)))
        self.articulation_status = tk.StringVar(
            value="未录制干声 (录制后自动上传云端)")
        self.local_models_dir = tk.StringVar(
            value=str(cfg.get("local_models_dir") or Path.home() / "RVCCloudModels"))
        self.tunnel_info = tk.StringVar(
            value="SSH 隧道: 未建立 (点「一键建立隧道」, 或测试连接/上传模型/"
                  "开始变声时会自动建立)")
        self._refresh_nav_status()
        self.status_text = tk.StringVar(value="就绪")
        self.latency_vars = {
            key: tk.StringVar(value="—")
            for key in ("e2e", "rtt", "inference", "buffer", "drops")
        }
        params = clamp_params(cfg.get("params", {}))
        self.param_vars = {
            d["key"]: tk.DoubleVar(value=float(params[d["key"]])) for d in PARAM_DEFS
        }
        self.f0_method = tk.StringVar(value=params["f0_method"])
        for var in list(self.param_vars.values()) + [self.f0_method]:
            var.trace_add("write", lambda *_a: self._on_param_changed())
        self.articulation_enabled.trace_add(
            "write", lambda *_a: self._on_param_changed())

        self.cloud_host = tk.StringVar(value=str(cfg.get("cloud_host", "")))
        self.cloud_port = tk.StringVar(value=str(cfg.get("cloud_port", 22)))
        self.cloud_user = tk.StringVar(value=str(cfg.get("cloud_user", "root")))
        self.cloud_password = tk.StringVar(value="")  # session-only secret
        self.cloud_key_path = tk.StringVar(value=str(cfg.get("cloud_key_path", "")))
        self.cloud_install_dir = tk.StringVar(
            value=str(cfg.get("cloud_install_dir", cloud_mod.DEFAULT_INSTALL_DIR)))
        self.gpu_type = tk.StringVar(
            value=normalize_gpu_type(cfg.get("gpu_type")))
        # Provider preset.  Presets only prefill hints/defaults
        # (see cloud.preset_defaults); package/env-pack links are
        # internal (not shown in the UI) and follow the GPU type.
        # Saved legacy default links (EA .zip, now 404) migrate to
        # the current .7z defaults; custom saved links are kept.
        self.cloud_preset = tk.StringVar(
            value=cloud_mod.normalize_cloud_preset(cfg.get("cloud_preset")))
        saved_url = cfg.get("cloud_package_url", "")
        self.cloud_package_url = tk.StringVar(
            value=cloud_mod.migrate_package_url(
                saved_url, self.gpu_type.get()))
        # Only a genuinely custom saved link wins over GPU defaults.
        self._package_url_edited = cloud_mod.package_url_is_custom(
            saved_url)
        # Env pack (optional prebuilt .venv): None in config = never
        # saved -> GPU default (normal: cu118 pack; 50-series: empty,
        # no pack yet, pip path).  Saved "" = user cleared it.
        _saved_env = cfg.get("cloud_env_pack_url")
        self.cloud_env_pack_url = tk.StringVar(
            value=cloud_mod.migrate_env_pack_url(
                _saved_env, self.gpu_type.get()))
        self._env_pack_url_edited = cloud_mod.env_pack_url_is_custom(
            _saved_env)
        self._applying_cloud_preset = False
        # Last applied preset, so a switch can tell whether the work
        # directory still holds that preset's default (follow the new
        # default) or was manually edited (preserve it).
        self._last_cloud_preset = self.cloud_preset.get()
        _preset = cloud_mod.preset_defaults(
            self.cloud_preset.get(), self.gpu_type.get())
        self.cloud_preset_hint = tk.StringVar(
            value=_preset["ssh_hint"] + "\n" + _preset["image_hint"])
        # One-click deploy progress panel state (cloud page).  Kept in
        # vars/widgets that persist across page switches, so leaving
        # and returning to the cloud page never loses the progress.
        self._deploy_running = False
        self._deploy_started_at: float | None = None
        self._deploy_step = ""
        self._deploy_tick_id = None
        self.deploy_status_text = tk.StringVar(value="尚未部署")
        self.deploy_elapsed_text = tk.StringVar(value="")
        self.cloud_preset_buttons: list = []
        self.cloud_deploy_button = None
        self.deploy_progress_panel = None
        self.deploy_progress_bar = None
        self.deploy_log = None
        self.gpu_package_info = tk.StringVar(value="")
        self._update_gpu_package_info()
        self.gpu_type.trace_add(
            "write", lambda *_a: self._on_gpu_type_changed())
        self.cloud_package_url.trace_add(
            "write", lambda *_a: self._on_package_url_changed())
        self.cloud_env_pack_url.trace_add(
            "write", lambda *_a: self._on_env_pack_url_changed())
        self.ssh_command = tk.StringVar(value="")
        self.autodl_token = tk.StringVar(value="")  # session-only secret
        self.autodl_endpoint = tk.StringVar(value=str(cfg.get("autodl_endpoint", "")))
        self.autodl_result = tk.StringVar(value="余额: 未查询")


    def _init_styles(self) -> None:
        ctk.set_appearance_mode("dark")
        ctk.set_default_color_theme("blue")
        self._appearance = "dark"

    def _build_layout(self) -> None:
        self.grid_rowconfigure(0, weight=1)
        self.grid_rowconfigure(1, weight=0, minsize=34)
        self.grid_columnconfigure(0, weight=0, minsize=248)
        self.grid_columnconfigure(1, weight=1)
        # ---- left navigation
        nav = ctk.CTkFrame(self, fg_color=C_NAV, corner_radius=0, width=248)
        nav.grid(row=0, column=0, sticky="nsew")
        nav.grid_propagate(False)
        logo = ctk.CTkFrame(nav, fg_color="transparent")
        logo.pack(fill="x", padx=24, pady=(26, 18))
        ctk.CTkLabel(logo, text="◉", font=self._font(30, True),
                     text_color=C_PINK).pack(side="left", padx=(0, 10))
        titles = ctk.CTkFrame(logo, fg_color="transparent")
        titles.pack(side="left")
        ctk.CTkLabel(titles, text="RVC Cloud", font=self._font(20, True),
                     text_color=C_TEXT).pack(anchor="w")
        ctk.CTkLabel(titles, text=f"云端实时变声 · v{APP_VERSION}",
                     font=self._font(11), text_color=C_MUTED).pack(anchor="w")
        self.nav_buttons = {}
        for key, label in (("voice", "🎙   变声"), ("params", "🎚   参数"),
                           ("cloud", "☁   云端")):
            btn = ctk.CTkButton(
                nav, text=label, anchor="w", height=48, corner_radius=12,
                fg_color="transparent", hover_color=C_CARD2,
                text_color=C_MUTED, font=self._font(15),
                command=lambda k=key: self.show_page(k))
            btn.pack(fill="x", padx=16, pady=4)
            self.nav_buttons[key] = btn
        # bottom status + theme
        bottom = ctk.CTkFrame(nav, fg_color=C_CARD2, corner_radius=14,
                              border_width=1, border_color=C_BORDER)
        bottom.pack(side="bottom", fill="x", padx=16, pady=16)
        self.nav_conn_var = tk.StringVar(value="云端: 未连接")
        self.nav_model_var = tk.StringVar(value="模型: 未选择")
        self.nav_device_var = tk.StringVar(value="设备: —")
        for var in (self.nav_conn_var, self.nav_model_var, self.nav_device_var):
            ctk.CTkLabel(bottom, textvariable=var, font=self._font(11),
                         text_color=C_MUTED, anchor="w",
                         wraplength=190, justify="left").pack(
                             fill="x", padx=14, pady=3)
        self.theme_switch = ctk.CTkSegmentedButton(
            bottom, values=["深色", "浅色", "系统"], height=32,
            corner_radius=10, fg_color=C_INPUT,
            selected_color=C_PINK, selected_hover_color=C_PINK_HOVER,
            unselected_color=C_INPUT, unselected_hover_color=C_CARD2,
            text_color=C_TEXT, font=self._font(11),
            command=self._set_appearance)
        self.theme_switch.set("深色")
        self.theme_switch.pack(fill="x", padx=12, pady=(8, 12))
        # ---- main column: header + pages
        main = ctk.CTkFrame(self, fg_color=C_BG, corner_radius=0)
        main.grid(row=0, column=1, sticky="nsew")
        main.grid_rowconfigure(1, weight=1)
        main.grid_columnconfigure(0, weight=1)
        header = ctk.CTkFrame(main, fg_color="transparent")
        header.grid(row=0, column=0, sticky="ew", padx=24, pady=(22, 12))
        left = ctk.CTkFrame(header, fg_color="transparent")
        left.pack(side="left")
        self.page_title = ctk.CTkLabel(left, text="变声",
                                       font=self._font(26, True),
                                       text_color=C_TEXT)
        self.page_title.pack(anchor="w")
        self.page_desc = ctk.CTkLabel(
            left, text="连接云端、选择模型与设备, 开始实时变声",
            font=self._font(12), text_color=C_MUTED)
        self.page_desc.pack(anchor="w", pady=(2, 0))
        self.conn_pill_var = tk.StringVar(value="未连接")
        self.conn_pill = self._pill(header, self.conn_pill_var, RED)
        self.conn_pill.pack(side="right", pady=8)
        content = ctk.CTkFrame(main, fg_color="transparent")
        content.grid(row=1, column=0, sticky="nsew")
        content.grid_rowconfigure(0, weight=1)
        content.grid_columnconfigure(0, weight=1)
        self.pages = {}
        self._page_inners = {}
        for key in ("voice", "params", "cloud"):
            page = ctk.CTkScrollableFrame(
                content, fg_color="transparent", corner_radius=0,
                scrollbar_button_color=C_BORDER,
                scrollbar_button_hover_color=C_PINK)
            page.grid(row=0, column=0, sticky="nsew")
            self.pages[key] = page
            self._page_inners[key] = page
        self._build_voice_page(self._page_inners["voice"])
        self._build_params_page(self._page_inners["params"])
        self._build_cloud_page(self._page_inners["cloud"])
        # ---- fixed status bar
        status = ctk.CTkFrame(self, fg_color=C_NAV, corner_radius=0,
                              height=34)
        status.grid(row=1, column=0, columnspan=2, sticky="ew")
        status.grid_propagate(False)
        self._status_label = ctk.CTkLabel(
            status, textvariable=self.status_text, font=self._font(11),
            text_color=C_MUTED, anchor="w")
        self._status_label.pack(side="left", fill="x", expand=True, padx=16)
        ctk.CTkLabel(status, text="令牌/密码仅存会话内存",
                     font=self._font(11), text_color=C_MUTED).pack(
                         side="right", padx=16)
        self.show_page("voice")

    def _set_appearance(self, choice: str) -> None:
        mode = {"深色": "dark", "浅色": "light", "系统": "system"}[choice]
        self._appearance = mode
        ctk.set_appearance_mode(mode)

    def _refresh_nav_status(self) -> None:
        if not hasattr(self, "nav_conn_var"):
            return
        active = self._tunnel_active() if hasattr(self, "tunnel") else False
        connected = bool(self.client and self.client.connected)
        text = "云端: 已连接" if connected else (
            "云端: 隧道已建立" if active else "云端: 未连接")
        self.nav_conn_var.set(text)
        self.conn_pill_var.set(text.replace("云端: ", ""))
        self.conn_pill.dot.configure(
            text_color=GREEN if connected else AMBER if active else RED)
        entry = self._selected_model_entry() \
            if hasattr(self, "model_list_frame") else None
        self.nav_model_var.set(
            f"模型: {entry['name']}" if entry else "模型: 未选择")
        mic = self.mic_choice.get()
        self.nav_device_var.set(
            f"麦克风: {mic[:28]}…" if len(mic) > 28 else
            f"麦克风: {mic or '—'}")


    def _on_canvas_configure(self, *args) -> None:
        pass  # CTkScrollableFrame handles sizing now

    def show_page(self, key: str) -> None:
        for name, page in self.pages.items():
            if name == key:
                page.grid()
            else:
                page.grid_remove()
        titles = {
            "voice": ("变声", "连接云端、选择模型与设备, 开始实时变声"),
            "params": ("参数", "预设与 RVC / 流式参数, 修改后自动下发云端"),
            "cloud": ("云端", "SSH 服务器、一键部署与服务管理"),
        }
        title, desc = titles[key]
        self.page_title.configure(text=title)
        self.page_desc.configure(text=desc)
        for name, btn in self.nav_buttons.items():
            if name == key:
                btn.configure(fg_color=C_PINK_SOFT, text_color=C_PINK,
                              font=self._font(15, True))
            else:
                btn.configure(fg_color="transparent", text_color=C_MUTED,
                              font=self._font(15))
        self.current_page = key
        self._refresh_nav_status()

    # ------------------------------------------------------------ UI helpers
    def _font(self, size=12, bold=False):
        return ctk.CTkFont(family="Microsoft YaHei UI", size=size,
                           weight="bold" if bold else "normal")

    def _section(self, parent, title: str, desc: str = ""):
        card = ctk.CTkFrame(parent, fg_color=C_CARD, corner_radius=16,
                            border_width=1, border_color=C_BORDER)
        card.pack(fill="x", expand=True, padx=24, pady=(0, 16))
        head = ctk.CTkFrame(card, fg_color="transparent")
        head.pack(fill="x", padx=20, pady=(16, 4))
        ctk.CTkLabel(head, text=title, font=self._font(16, True),
                     text_color=C_TEXT).pack(side="left")
        if desc:
            ctk.CTkLabel(card, text=desc, font=self._font(11),
                         text_color=C_MUTED, wraplength=1050,
                         justify="left").pack(anchor="w", padx=20, pady=(0, 6))
        body = ctk.CTkFrame(card, fg_color="transparent")
        body.pack(fill="x", padx=20, pady=(4, 16))
        card.body = body
        return body

    def _btn(self, parent, text, command, kind="ghost", width=120, height=38):
        colors = {
            "primary": (C_PINK, C_PINK_HOVER, "#ffffff"),
            "ghost": (C_CARD2, C_INPUT, C_TEXT),
            "danger": (("#ffe1e1", "#3d2226"), ("#ffd0d0", "#4d2a2e"), RED),
        }[kind]
        return ctk.CTkButton(
            parent, text=text, command=command, width=width, height=height,
            corner_radius=10, fg_color=colors[0], hover_color=colors[1],
            text_color=colors[2], font=self._font(12, kind == "primary"),
            border_width=1 if kind == "ghost" else 0, border_color=C_BORDER)

    def _label(self, parent, text, muted=False, size=12, bold=False, **kw):
        return ctk.CTkLabel(parent, text=text, font=self._font(size, bold),
                            text_color=C_MUTED if muted else C_TEXT, **kw)

    def _muted(self, parent, text=None, var=None, wrap=1050):
        kw = dict(font=self._font(11), text_color=C_MUTED,
                  wraplength=wrap, justify="left", anchor="w")
        if var is not None:
            kw["textvariable"] = var
        else:
            kw["text"] = text or ""
        lab = ctk.CTkLabel(parent, **kw)
        lab.pack(anchor="w", fill="x", pady=(2, 4))
        return lab

    def _entry(self, parent, var, width=220, show=None, placeholder=""):
        return ctk.CTkEntry(
            parent, textvariable=var, width=width, height=38,
            corner_radius=10, fg_color=C_INPUT, border_color=C_BORDER,
            border_width=1, text_color=C_TEXT, font=self._font(12),
            show=show or "", placeholder_text=placeholder)

    def _field(self, parent, label: str, var, width: int = 22,
               show: str | None = None):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=5)
        self._label(row, label, muted=True).pack(side="left")
        entry = self._entry(row, var, width=400, show=show)
        entry.pack(side="left", fill="x", expand=True, padx=(16, 0))
        return entry

    def _combo(self, parent, var, values=None):
        combo = ctk.CTkComboBox(
            parent, variable=var, values=list(values or [""]),
            state="readonly", height=40, corner_radius=10,
            fg_color=C_INPUT, border_color=C_BORDER, button_color=C_CARD2,
            button_hover_color=C_PINK, dropdown_fg_color=C_CARD,
            text_color=C_TEXT, font=self._font(12),
            dropdown_font=self._font(12))
        return combo

    def _row(self, parent, pady=5):
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", pady=pady)
        return row

    def _pill(self, parent, var, color=C_MUTED):
        pill = ctk.CTkFrame(parent, fg_color=C_CARD2, corner_radius=999,
                            border_width=1, border_color=C_BORDER)
        dot = ctk.CTkLabel(pill, text="●", font=self._font(10),
                           text_color=color)
        dot.pack(side="left", padx=(10, 4), pady=4)
        lab = ctk.CTkLabel(pill, textvariable=var, font=self._font(11),
                           text_color=C_TEXT)
        lab.pack(side="left", padx=(0, 12), pady=4)
        pill.dot = dot
        pill.label = lab
        return pill

    def set_status(self, text: str) -> None:
        self.status_text.set(text)

    def _warn_if_passthrough(self, meta) -> bool:
        """Loud warning when the server engine is passthrough.

        ``meta`` is a READY / MODEL_STATE / stats dict carrying
        ``engine_status``.  Returns True when a warning was shown.
        Without this the client happily shows 已加载/变声中 while the
        server only pitch-shifts (2026-12-15 incident).
        """
        if not isinstance(meta, dict):
            return False
        warning = cloud_mod.passthrough_warning(
            meta.get("engine_status"), str(meta.get("engine") or ""))
        if not warning:
            return False
        self.set_status("警告: RVC 引擎未加载, 当前是直通假变声")
        self.cloud_log_line("警告: " + warning.replace("\n", " "))
        messagebox.showwarning("RVC 引擎未加载 (直通假变声)", warning)
        return True

    def _poll_ui_queue(self) -> None:
        try:
            while True:
                kind, payload = self.ui_queue.get_nowait()
                if kind == "status":
                    self.set_status(payload)
                elif kind == "log":
                    self._append_cloud_log(payload)
                elif kind == "models":
                    self.remote_models = payload
                    self.refresh_model_list()
                elif kind == "stats":
                    inference = payload.get("inference_ms")
                    if inference is not None:
                        self.last_inference_ms = float(inference)
                    self._update_latency_panel()
                    if self.streaming and not self._passthrough_warned:
                        # READY may predate model selection; stats
                        # carry the live engine_status.
                        if self._warn_if_passthrough(payload):
                            self._passthrough_warned = True
                elif kind == "error_dialog":
                    messagebox.showerror("RVCLink", payload)
                elif kind == "info_dialog":
                    messagebox.showinfo("RVCLink", payload)
                elif kind == "confirm_host_key":
                    hostname, key_name, fingerprint, event, box = payload
                    box["ok"] = messagebox.askyesno(
                        "确认 SSH 主机密钥",
                        f"首次连接 {hostname}, 未在 known_hosts 中找到其密钥。\n\n"
                        f"密钥类型: {key_name}\n指纹: {fingerprint}\n\n"
                        "请与云厂商控制台显示的指纹核对一致后再信任。是否信任并保存?")
                    event.set()
                elif kind == "call":
                    payload()
        except queue.Empty:
            pass
        self.after(100, self._poll_ui_queue)

    def run_async(self, label: str, fn, on_done=None, on_error=None) -> None:
        """Run fn() in a thread; callbacks run on the UI thread.

        ``on_error(exc)`` replaces the default error dialog (the status
        line still reports the failure), letting callers offer e.g.
        建立隧道并重试 instead of a bare OS error.
        """
        self.set_status(f"{label}…")

        def worker():
            try:
                result = fn()
            except Exception as exc:
                self.ui_queue.put(("status", f"{label}失败: {exc}"))
                if on_error is not None:
                    self.ui_queue.put(("call", lambda: on_error(exc)))
                else:
                    self.ui_queue.put(("error_dialog", f"{label}失败:\n{exc}"))
                return
            self.ui_queue.put(("status", f"{label}完成"))
            if on_done:
                self.ui_queue.put(("call", lambda: on_done(result)))

        threading.Thread(target=worker, daemon=True).start()

    def _confirm_host_key(self, hostname, key_name, fingerprint) -> bool:
        event = threading.Event()
        box: dict = {}
        self.ui_queue.put(("confirm_host_key",
                           (hostname, key_name, fingerprint, event, box)))
        event.wait(timeout=180)
        return bool(box.get("ok"))

    # ------------------------------------------------------------ 变声 page
    def _build_voice_page(self, page) -> None:
        conn = self._section(page, "云端连接",
                             "服务只监听云端本机端口, 本机通过 SSH 隧道访问")
        row = self._row(conn)
        self._label(row, "服务器地址", muted=True).pack(side="left")
        self._entry(row, self.server_host, width=200).pack(
            side="left", padx=(12, 16))
        self._label(row, "端口", muted=True).pack(side="left")
        self._entry(row, self.server_port, width=90).pack(
            side="left", padx=(12, 16))
        self._label(row, "令牌", muted=True).pack(side="left")
        self._token_entry = self._entry(row, self.server_token, width=260,
                                        show="*")
        self._token_entry.pack(side="left", fill="x", expand=True, padx=(12, 8))
        self._token_visible = False

        def _toggle_token():
            self._token_visible = not self._token_visible
            self._token_entry.configure(
                show="" if self._token_visible else "*")
            toggle.configure(text="隐藏" if self._token_visible else "显示")

        toggle = self._btn(row, "显示", _toggle_token, width=64)
        toggle.pack(side="left")
        row2 = self._row(conn)
        self._btn(row2, "测试连接", self.test_connection,
                  kind="primary").pack(side="left", padx=(0, 8))
        self.voice_tunnel_button = self._btn(
            row2, "一键建立隧道", self.cloud_toggle_tunnel, width=140)
        self.voice_tunnel_button.pack(side="left", padx=(0, 8))
        for text, cmd in (("设备列表", self.show_device_list),
                          ("保存配置", lambda: self.save_config_ui()),
                          ("载入配置", lambda: self.load_config_ui())):
            self._btn(row2, text, cmd).pack(side="left", padx=(0, 8))
        self._muted(conn, var=self.tunnel_info)

        models = self._section(page, "模型", "本地与云端模型, 点击选择")
        self.model_list_frame = ctk.CTkFrame(models, fg_color="transparent")
        self.model_list_frame.pack(fill="x", pady=4)
        self._selected_model_key = None
        self._model_row_widgets = []
        btns = self._row(models)
        for text, cmd, kind in (
                ("导入模型", self.import_model, "ghost"),
                ("上传到云端", self.upload_selected_model, "ghost"),
                ("使用", self.use_selected_model, "primary"),
                ("删除", self.delete_selected_model, "danger"),
                ("打开目录", self.open_models_dir, "ghost"),
                ("刷新云端模型", self.refresh_remote_models, "ghost")):
            self._btn(btns, text, cmd, kind=kind, width=128).pack(
                side="left", padx=(0, 8))

        devices = self._section(page, "音频设备")
        for icon, label, var, attr in (
                ("🎙", "麦克风输入", self.mic_choice, "mic_combo"),
                ("🔊", "音频输出", self.output_choice, "output_combo")):
            card = ctk.CTkFrame(devices, fg_color=C_CARD2, corner_radius=12,
                                border_width=1, border_color=C_BORDER)
            card.pack(fill="x", pady=5)
            inner = ctk.CTkFrame(card, fg_color="transparent")
            inner.pack(fill="x", padx=16, pady=12)
            self._label(inner, f"{icon}  {label}", bold=True).pack(
                side="left")
            combo = self._combo(inner, var)
            combo.pack(side="left", fill="x", expand=True, padx=(16, 0))
            setattr(self, attr, combo)
        row = self._row(devices)
        ctk.CTkSwitch(row, text="WASAPI 独占模式 (Windows)",
                      variable=self.wasapi_exclusive, font=self._font(12),
                      text_color=C_TEXT, progress_color=C_PINK,
                      button_color="#ffffff", button_hover_color=C_PINK_SOFT
                      ).pack(side="left")
        self._btn(row, "刷新设备", lambda: self.refresh_devices()).pack(
            side="left", padx=16)
        self.device_note = tk.StringVar(value="")
        self._muted(devices, var=self.device_note)

        artic = self._section(page, "咬字算法",
                              "本地录制约 5 秒干声并上传云端, 提升咬字清晰度")
        row = self._row(artic)
        ctk.CTkSwitch(row, text="启用咬字算法",
                      variable=self.articulation_enabled,
                      font=self._font(13, True), text_color=C_TEXT,
                      progress_color=C_PINK, button_color="#ffffff",
                      button_hover_color=C_PINK_SOFT).pack(side="left")
        self.articulation_record_button = self._btn(
            row, "录制干声", self.record_articulation_pad, kind="primary")
        self.articulation_record_button.pack(side="left", padx=16)
        self._label(row, "", muted=True)
        ctk.CTkLabel(row, textvariable=self.articulation_status,
                     font=self._font(12), text_color=C_MUTED).pack(side="left")
        self._muted(artic, "使用步骤: 1) 确保已连接云端并建立隧道; "
                           "2) 点「录制干声」, 对着本地麦克风连续说话约 5 秒, "
                           "录完自动上传云端; 3) 打开「启用咬字算法」"
                           "(需额外推理时长 > 0); 4) 选择模型, 点击「开始变声」。")

        latency = self._section(page, "实时延迟")
        row = self._row(latency)
        for key, label in (("e2e", "端到端"), ("rtt", "网络往返"),
                           ("inference", "云端推理"), ("buffer", "播放缓冲"),
                           ("drops", "丢块 / 欠载")):
            cell = ctk.CTkFrame(row, fg_color=C_CARD2, corner_radius=12,
                                border_width=1, border_color=C_BORDER)
            cell.pack(side="left", expand=True, fill="x", padx=5)
            ctk.CTkLabel(cell, text=label, font=self._font(11),
                         text_color=C_MUTED).pack(pady=(10, 0))
            value = ctk.CTkLabel(
                cell, textvariable=self.latency_vars[key],
                font=self._font(19, True), text_color=C_TEXT)
            value.pack(pady=(0, 10))
            self._latency_value_labels[key] = value

        self.start_button = ctk.CTkButton(
            page, text="▶  开始变声", command=self.toggle_streaming,
            height=58, corner_radius=14, fg_color=C_PINK,
            hover_color=C_PINK_HOVER, text_color="#ffffff",
            font=self._font(17, True))
        self.start_button.pack(fill="x", padx=24, pady=(2, 24))

    def refresh_devices(self, silent: bool = False) -> None:
        self.input_devices, self.output_devices, error = list_audio_devices()
        self.mic_combo.configure(values=[d["label"] for d in self.input_devices])
        self.output_combo.configure(values=[d["label"] for d in self.output_devices])
        if self.input_devices and self.mic_choice.get() not in [
                d["label"] for d in self.input_devices]:
            self.mic_choice.set(self.input_devices[0]["label"])
        if self.output_devices and self.output_choice.get() not in [
                d["label"] for d in self.output_devices]:
            self.output_choice.set(self.output_devices[0]["label"])
        if error:
            self.device_note.set(error)
            if not silent:
                self.set_status(error)
        else:
            note = (f"输入设备 {len(self.input_devices)} 个, "
                    f"输出设备 {len(self.output_devices)} 个")
            if any("wasapi" in d.get("hostapi", "").lower()
                   for d in self.input_devices + self.output_devices):
                note += ("; 优先选 (Windows WASAPI) 版本的设备且"
                         "不开独占 (实测切屏最稳), MME 版可作备选; "
                         "WASAPI 独占切屏时可能断音, DirectSound "
                         "版丢块/欠载明显更多")
            self.device_note.set(note)
            if not silent:
                self.set_status("设备已刷新")

    def show_device_list(self) -> None:
        self.refresh_devices(silent=True)
        window = tk.Toplevel(self)
        window.title("音频设备列表")
        window.geometry("640x420")
        window.configure(fg_color=C_BG)
        text = ctk.CTkTextbox(window, fg_color=C_CARD, text_color=C_TEXT, wrap="none", font=self._font(11))
        text.pack(fill="both", expand=True, padx=10, pady=10)
        if sd is None:
            text.insert("end", "未安装 sounddevice, 无法枚举设备。\n"
                               "请执行: pip install sounddevice\n")
        else:
            text.insert("end", "== 输入设备 (麦克风) ==\n")
            for dev in self.input_devices:
                text.insert("end", f"{dev['label']}  默认采样率 {dev['default_samplerate']} Hz\n")
            text.insert("end", "\n== 输出设备 ==\n")
            for dev in self.output_devices:
                text.insert("end", f"{dev['label']}  默认采样率 {dev['default_samplerate']} Hz\n")
            if not self.input_devices and not self.output_devices:
                text.insert("end", "未发现任何音频设备。\n")
        text.configure(state="disabled")

    def _selected_device(self, devices: list, label: str):
        for dev in devices:
            if dev["label"] == label:
                return dev
        return devices[0] if devices else None

    # ------------------------------------------------------ 咬字干声录制
    def record_articulation_pad(self) -> None:
        """Record ~5 s dry voice locally, then upload it to the cloud.

        Local recording is deliberate: through the cloud tunnel the
        mic latency would eat into the 5 s and hurt the pad quality.
        """
        if self.streaming or self.audio_active:
            messagebox.showwarning(
                "录制干声", "变声进行中不能录制干声, 请先停止变声。")
            return
        if self._articulation_recording:
            return
        if sd is None:
            messagebox.showerror(
                "录制干声", "未安装 sounddevice, 无法录制本地麦克风。")
            return
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        install_dir = self.cloud_install_dir.get().strip()
        self.refresh_devices(silent=True)
        mic = self._selected_device(self.input_devices, self.mic_choice.get())
        if mic is None:
            messagebox.showerror(
                "录制干声", "未发现麦克风输入设备, 请检查后点「刷新设备」。")
            return
        # Same stream params as _start_audio input (large streaming
        # blocksize); a 1024 block is rejected by ASIOVADPRO WASAPI
        # with PaErrorCode -9999.  Fallback chain if opening fails.
        try:
            default_index = sd.default.device[0]
        except Exception:
            default_index = None
        candidates = record_stream_candidates(
            mic, self.input_devices,
            float(self.param_vars["sample_length"].get()),
            default_index=default_index)
        rate = candidates[0]["samplerate"]
        total_frames = int(rate * ARTICULATION_RECORD_SECONDS)
        used = {}  # candidate actually opened (fallback may differ)
        chunks: list = []
        recorded = [0]
        cancel = threading.Event()
        done = threading.Event()
        error_box: dict = {}

        dialog = tk.Toplevel(self)
        dialog.title("录制干声")
        dialog.configure(fg_color=C_CARD)
        dialog.transient(self)
        dialog.grab_set()
        self._label(dialog, "请对着麦克风连续说话 (清唱或朗读均可)", bold=True).pack(anchor="w", padx=18, pady=(16, 4))
        self._label(dialog, f"设备:  {mic['label']}", muted=True, size=11).pack(anchor="w", padx=18)
        progress_text = tk.StringVar(value="已录制 0.0 秒   剩余 5 秒")
        ctk.CTkLabel(dialog, textvariable=progress_text, font=self._font(12), text_color=C_TEXT).pack(anchor="w", padx=18, pady=8)
        bar = ctk.CTkProgressBar(dialog, width=420, height=12, corner_radius=999, progress_color=C_PINK, fg_color=C_INPUT)
        bar.set(0)
        bar.pack(fill="x", padx=18, pady=(0, 12))

        def _cancel():
            cancel.set()

        self._btn(dialog, "取消", _cancel).pack(anchor="w", padx=18, pady=(0, 16))
        dialog.protocol("WM_DELETE_WINDOW", _cancel)

        def _callback(data, frames, _time, _status):
            if cancel.is_set():
                return
            chunks.append(bytes(data))
            recorded[0] += frames
            if recorded[0] >= used.get("total_frames", total_frames):
                done.set()

        def _record_thread():
            stream = None
            try:
                stream, cand, errors = open_record_stream(
                    sd, candidates, _callback,
                    wasapi_exclusive=bool(self.wasapi_exclusive.get()))
                used.update(cand)
                used["total_frames"] = int(
                    cand["samplerate"] * ARTICULATION_RECORD_SECONDS)
                used["errors"] = errors
                deadline = time.monotonic() + ARTICULATION_RECORD_SECONDS + 2
                while not done.is_set() and not cancel.is_set() \
                        and time.monotonic() < deadline:
                    done.wait(timeout=0.1)
            except Exception as exc:  # noqa: BLE001 - shown to user
                error_box["error"] = exc
            finally:
                if stream is not None:
                    try:
                        stream.stop()
                        stream.close()
                    except Exception:
                        pass
                self.ui_queue.put(("call", _finish))

        def _tick():
            if not dialog.winfo_exists():
                return
            cur_rate = used.get("samplerate", rate)
            cur_total = used.get("total_frames", total_frames)
            elapsed = min(recorded[0] / cur_rate,
                          ARTICULATION_RECORD_SECONDS)
            progress_text.set(
                f"已录制 {elapsed:.1f} 秒   "
                f"剩余 {max(0, int(round(ARTICULATION_RECORD_SECONDS - elapsed)))} 秒")
            bar.set(min(recorded[0], cur_total) / max(cur_total, 1))
            if not done.is_set() and not cancel.is_set() \
                    and "error" not in error_box:
                dialog.after(100, _tick)

        def _finish():
            self._articulation_recording = False
            self.articulation_record_button.configure(state="normal")
            if dialog.winfo_exists():
                dialog.grab_release()
                dialog.destroy()
            if cancel.is_set():
                self.articulation_status.set("录制已取消")
                self.set_status("干声录制已取消")
                return
            if "error" in error_box:
                self.articulation_status.set("录制失败")
                messagebox.showerror(
                    "录制干声失败", f"麦克风录制失败: {error_box['error']}")
                return
            cur_rate = used.get("samplerate", rate)
            cur_total = used.get("total_frames", total_frames)
            if used:
                note = (f"干声录制设备: {used['note']} {used['label']} "
                        f"{cur_rate}Hz")
                if used.get("errors"):
                    note += f" (回退, 前序失败: {used['errors'][0]})"
                self.set_status(note)
            pcm = b"".join(chunks)[:cur_total * 2]
            peak_db = pcm16_peak_dbfs(pcm)
            if peak_db < ARTICULATION_QUIET_PEAK_DBFS:
                if not messagebox.askyesno(
                        "干声太安静",
                        f"录到的声音很小 (峰值 {peak_db:.0f} dBFS), "
                        "咬字效果会很差。建议靠近麦克风大声连续说话重录。\n\n"
                        "仍要上传这段干声吗?"):
                    self.articulation_status.set(
                        "干声太安静, 未上传 (请重录)")
                    return
            local_path = default_config_path().parent / \
                "articulation_pad.wav"
            try:
                write_wav_pcm16(local_path, pcm, cur_rate)
            except OSError as exc:
                messagebox.showerror("录制干声失败", f"保存干声失败: {exc}")
                return
            self.articulation_status.set("录制完成, 正在上传云端…")

            def _uploaded(remote):
                self.articulation_status.set("干声已上传云端 ✓")
                messagebox.showinfo(
                    "录制干声",
                    f"干声已上传到云端:\n{remote}\n\n"
                    "勾选「启用咬字算法」后开始变声即可生效。")

            def _upload_failed(exc):
                self.articulation_status.set("干声上传失败 (本地已保存)")

            self.run_async(
                "上传咬字干声",
                lambda: cloud_mod.upload_articulation_pad(
                    local_path, install_dir, **kwargs),
                on_done=_uploaded, on_error=_upload_failed)

        self._articulation_recording = True
        self.articulation_record_button.configure(state="disabled")
        self.articulation_status.set("录制中… 请连续说话约 5 秒")
        threading.Thread(target=_record_thread, daemon=True,
                         name="articulation-record").start()
        dialog.after(100, _tick)

    # -------------------------------------------------------------- models
    def _local_models(self) -> list:
        directory = Path(self.local_models_dir.get()).expanduser()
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
    def _format_size(size: int) -> str:
        value = float(size)
        for unit in ("B", "KB", "MB", "GB"):
            if value < 1024 or unit == "GB":
                return f"{value:.1f} {unit}" if unit != "B" else f"{int(value)} B"
            value /= 1024
        return f"{value:.1f} GB"

    def refresh_model_list(self) -> None:
        if not hasattr(self, "model_list_frame"):
            return
        selected = self._selected_model_entry()
        for child in self.model_list_frame.winfo_children():
            child.destroy()
        self.model_rows = {}
        self._model_row_widgets = []
        rows = self._local_models() + list(self.remote_models)
        if not rows:
            ctk.CTkLabel(self.model_list_frame,
                         text="暂无模型, 点「导入模型」添加 .pth / .index 文件",
                         font=self._font(12), text_color=C_MUTED).pack(
                             anchor="w", pady=14)
            return
        for idx, entry in enumerate(rows):
            key = (entry.get("name"), entry.get("source"))
            self.model_rows[key] = entry
            is_selected = bool(selected and key == (
                selected.get("name"), selected.get("source")))
            if is_selected:
                self._selected_model_key = key
            row = ctk.CTkFrame(
                self.model_list_frame, corner_radius=12, border_width=1,
                fg_color=C_PINK_SOFT if is_selected else C_CARD2,
                border_color=C_PINK if is_selected else C_BORDER)
            row.pack(fill="x", pady=4)
            inner = ctk.CTkFrame(row, fg_color="transparent")
            inner.pack(fill="x", padx=16, pady=10)
            ctk.CTkLabel(inner, text="🎵", font=self._font(18),
                         text_color=C_PINK).pack(side="left", padx=(0, 12))
            name_box = ctk.CTkFrame(inner, fg_color="transparent")
            name_box.pack(side="left", fill="x", expand=True)
            ctk.CTkLabel(name_box, text=str(entry.get("name", "?")),
                         font=self._font(14, True), text_color=C_TEXT,
                         anchor="w").pack(anchor="w")
            ctk.CTkLabel(
                name_box,
                text=f"{entry.get('source', '?')} · "
                     f"{self._format_size(int(entry.get('size', 0)))}",
                font=self._font(11), text_color=C_MUTED,
                anchor="w").pack(anchor="w")
            state = str(entry.get("state", "?"))
            in_use = "已加载" in state or "使用中" in state
            badge = ctk.CTkLabel(
                inner, text=("● 使用中" if in_use else state),
                font=self._font(11, True), corner_radius=999,
                fg_color=C_PINK_SOFT if in_use else C_INPUT,
                text_color=C_PINK if in_use else C_MUTED)
            badge.pack(side="right", ipadx=10, ipady=3)

            def _select(_event=None, k=key):
                self._selected_model_key = k
                self.refresh_model_list()
                self._refresh_nav_status()

            for widget in (row, inner, name_box):
                widget.bind("<Button-1>", _select)
                widget.bind("<Double-Button-1>",
                            lambda _e, k=key: (setattr(
                                self, "_selected_model_key", k),
                                self.use_selected_model()))
            self._model_row_widgets.append(row)
        self._refresh_nav_status()

    def _selected_model_entry(self):
        key = getattr(self, "_selected_model_key", None)
        if key is None:
            return None
        return getattr(self, "model_rows", {}).get(key)

    def import_model(self) -> None:
        paths = filedialog.askopenfilenames(
            title="导入模型 (.pth / .index)",
            filetypes=[("RVC 模型", "*.pth *.index"), ("所有文件", "*.*")])
        if not paths:
            return
        directory = Path(self.local_models_dir.get()).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        copied = []
        for path in paths:
            dest = directory / Path(path).name
            shutil.copy2(path, dest)
            copied.append(dest.name)
        self.refresh_model_list()
        self.set_status(f"已导入本地模型目录: {', '.join(copied)}")

    def open_models_dir(self) -> None:
        directory = Path(self.local_models_dir.get()).expanduser()
        directory.mkdir(parents=True, exist_ok=True)
        try:
            if sys.platform.startswith("win"):
                os.startfile(str(directory))  # noqa: S606 - user-chosen dir
            elif sys.platform == "darwin":
                subprocess.Popen(["open", str(directory)])
            else:
                subprocess.Popen(["xdg-open", str(directory)])
        except OSError as exc:
            messagebox.showerror("打开目录失败", str(exc))

    def refresh_remote_models(self) -> None:
        def work():
            client = self._ensure_client()
            return client.request_models()

        def start():
            self._run_cloud_action(
                "刷新云端模型", work,
                on_done=lambda models: self._set_remote_models(models))

        self._ensure_tunnel_then("刷新云端模型", start)

    def _set_remote_models(self, models) -> None:
        self.remote_models = models
        self.refresh_model_list()
        self.set_status(f"云端模型 {len(models)} 个")

    def upload_selected_model(self) -> None:
        entry = self._selected_model_entry()
        if entry is None:
            messagebox.showinfo("上传到云端", "请先在模型列表中选择一个本地模型")
            return
        if entry.get("source") != "本地":
            messagebox.showinfo("上传到云端", "该模型已在云端, 无需上传")
            return
        self._upload_entry(entry)

    def _upload_entry(self, entry, then_use: bool = False) -> None:
        files = [Path(p) for p in entry.get("files", [])]
        files.sort(key=lambda p: 0 if p.suffix.lower() == ".pth" else 1)

        def work():
            client = self._ensure_client()
            for path in files:
                def progress(sent, total, name=path.name):
                    pct = sent * 100 // max(total, 1)
                    self.ui_queue.put(("status", f"上传 {name}: {pct}%"))
                client.upload_model(path, progress=progress)
            models = client.request_models()
            state = client.set_model(entry["name"]) if then_use else None
            return models, state

        def done(result):
            models, state = result
            self._set_remote_models(models)
            if state is not None:
                self.set_status(state.get("message", "已切换模型"))
                self._warn_if_passthrough(state)
            else:
                self.set_status(f"模型 {entry['name']} 已上传到云端")

        label = f"上传模型 {entry['name']}"
        self._ensure_tunnel_then(
            label,
            lambda: self._run_cloud_action(label, work, on_done=done))

    def use_selected_model(self) -> None:
        entry = self._selected_model_entry()
        if entry is None:
            messagebox.showinfo("使用模型", "请先选择一个模型")
            return
        if entry.get("source") == "本地":
            if messagebox.askyesno(
                    "使用模型",
                    f"本地模型 {entry['name']} 需要先上传到云端才能使用。是否上传并使用?"):
                self._upload_entry(entry, then_use=True)
            return

        def work():
            client = self._ensure_client()
            state = client.set_model(entry["name"])
            return state, client.request_models()

        def done(result):
            state, models = result
            self._set_remote_models(models)
            if state.get("ok"):
                self.set_status(state.get("message", "已切换模型"))
                self._warn_if_passthrough(state)
            else:
                messagebox.showerror("使用模型失败", state.get("message", "未知错误"))

        label = f"切换模型 {entry['name']}"
        self._ensure_tunnel_then(
            label,
            lambda: self._run_cloud_action(label, work, on_done=done))

    def delete_selected_model(self) -> None:
        entry = self._selected_model_entry()
        if entry is None:
            messagebox.showinfo("删除模型", "请先选择一个模型")
            return
        if not messagebox.askyesno(
                "删除模型",
                f"确定删除{entry.get('source')}模型 {entry['name']} 吗? 此操作不可恢复。"):
            return
        if entry.get("source") == "本地":
            for path in entry.get("files", []):
                Path(path).unlink(missing_ok=True)
            self.refresh_model_list()
            self.set_status(f"已删除本地模型 {entry['name']}")
            return

        def work():
            client = self._ensure_client()
            state = client.delete_model(entry["name"])
            return state, client.request_models()

        def done(result):
            state, models = result
            self._set_remote_models(models)
            self.set_status(state.get("message", "已删除"))

        label = f"删除云端模型 {entry['name']}"
        self._ensure_tunnel_then(
            label,
            lambda: self._run_cloud_action(label, work, on_done=done))

    # ---------------------------------------------------------- connection
    def _server_address(self):
        host = self.server_host.get().strip() or "127.0.0.1"
        try:
            port = int(self.server_port.get())
        except ValueError:
            raise ClientError(f"端口不合法: {self.server_port.get()!r}")
        return host, port

    def _make_client(self) -> RVCClient:
        host, port = self._server_address()
        return RVCClient(
            host, port, token=self.server_token.get(),
            on_audio=self._on_audio_out,
            on_stats=lambda meta: self.ui_queue.put(("stats", meta)),
            on_models=lambda models: self.ui_queue.put(("models", models)),
            on_error=lambda meta: self.ui_queue.put(
                ("status", f"服务端错误: {meta.get('message', '')}")),
            on_disconnect=lambda reason: self.ui_queue.put(
                ("call", lambda: self._on_disconnected(reason))),
        )

    def _ensure_client(self) -> RVCClient:
        """Connect (if needed) + HELLO + CONFIG. Safe from worker threads."""
        host, port = self._server_address()
        if self.client is not None and self.client.connected \
                and self.client.host == host and self.client.port == port \
                and self.client.token == self.server_token.get():
            return self.client
        if self.client is not None:
            self.client.disconnect()
        client = self._make_client()
        client.connect()
        self.client = client
        client.send_config(self.current_server_config())
        self.ui_queue.put(("models", client.models))
        return client

    def _on_disconnected(self, reason: str) -> None:
        if self.streaming:
            self.set_status(f"连接已断开: {reason}")
            self._stop_streaming_ui()

    # ------------------------------------------------- SSH tunnel (auto)
    # The cloud service only listens on the server's 127.0.0.1:8765;
    # every 变声页 action that talks to it goes through the tunnel
    # helpers below so the user never has to visit the 云端 page first.
    def _tunnel_active(self) -> bool:
        return self.tunnel is not None and self.tunnel.active

    def _sync_tunnel_ui(self, message: str | None = None) -> None:
        active = self._tunnel_active()
        voice_btn = getattr(self, "voice_tunnel_button", None)
        if voice_btn is not None:
            voice_btn.configure(text="断开隧道" if active else "一键建立隧道")
        cloud_btn = getattr(self, "tunnel_button", None)
        if cloud_btn is not None:
            cloud_btn.configure(text="断开隧道" if active else "建立隧道")
        if message is not None:
            self.tunnel_info.set(f"SSH 隧道: {message}")
        elif active:
            self.tunnel_info.set(f"SSH 隧道: {self.tunnel.describe()}")
        else:
            self.tunnel_info.set(
                "SSH 隧道: 未建立 (点「一键建立隧道」, 或测试连接/上传模型/"
                "开始变声时会自动建立)")

    def _apply_parsed_ssh(self, parsed: dict) -> None:
        self.cloud_host.set(parsed["host"])
        if parsed.get("port"):
            self.cloud_port.set(str(parsed["port"]))
        if parsed.get("user"):
            self.cloud_user.set(parsed["user"])
        if parsed.get("key_path"):
            self.cloud_key_path.set(parsed["key_path"])

    def _autofill_ssh_from_command(self) -> None:
        """Host field empty but 登录指令 filled -> parse and fill fields."""
        if self.cloud_host.get().strip():
            return
        command = self.ssh_command.get().strip()
        if not command:
            return
        try:
            parsed = parse_ssh_command(command)
        except ValueError:
            return  # _require_ssh_info will explain what is missing
        self._apply_parsed_ssh(parsed)
        self.cloud_log_line(
            f"已自动识别登录指令: {self.cloud_user.get()}"
            f"@{parsed['host']}:{self.cloud_port.get()}")

    @staticmethod
    def _ssh_missing(kwargs: dict) -> str:
        """'' when SSH info is complete, else what the user must fill."""
        missing = []
        if not kwargs.get("host"):
            missing.append("SSH 地址 (或在「登录指令」里粘贴完整的 ssh 登录指令)")
        if not kwargs.get("password") and not kwargs.get("key_path"):
            missing.append("密码或私钥路径 (二选一)")
        return "、".join(missing)

    def _require_ssh_info(self) -> dict | None:
        """SSH kwargs (auto-parsing 登录指令), or None after a dialog."""
        kwargs = self._cloud_kwargs()
        missing = self._ssh_missing(kwargs)
        if not missing:
            return kwargs
        if messagebox.askyesno(
                "还缺少 SSH 信息",
                f"建立隧道/连接云端需要先补齐: {missing}。\n\n"
                "这些在「云端」页填写 (密码只保存在本次会话内存中)。"
                "现在去云端页填写吗?"):
            self.show_page("cloud")
        return None

    def _start_tunnel_async(self, on_ready=None, on_failed=None) -> None:
        """Establish the tunnel (and fetch the token if empty) async.

        ``on_ready()`` / ``on_failed(exc)`` run on the UI thread.  When
        SSH info is missing a dialog has already been shown and neither
        callback fires.
        """
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        try:
            local_port = int(self.server_port.get() or 8765)
        except ValueError:
            local_port = 8765
        install_dir = self.cloud_install_dir.get()
        fetch_token = not self.server_token.get().strip()
        if self._tunnel_active():
            # Redeploy/restart: drop the old forward before rebinding.
            self.tunnel.stop()
            self.tunnel = None
            self._sync_tunnel_ui()
        tunnel = cloud_mod.SSHTunnel(
            local_port=local_port, remote_port=8765, **kwargs)

        def work():
            message = tunnel.start()
            token, warning = "", ""
            if fetch_token:
                try:
                    token = cloud_mod.fetch_token(install_dir, **kwargs)
                except Exception as exc:  # non-fatal, surfaced below
                    warning = (f"自动读取云端令牌失败: {exc} "
                               "(可手动填写令牌, 或重新一键部署)")
            return message, token, warning

        def done(result):
            message, token, warning = result
            self.tunnel = tunnel
            self.server_host.set("127.0.0.1")
            self.server_port.set(str(local_port))
            if token:
                self.server_token.set(token)
                self.cloud_log_line("已自动读取云端令牌并填入变声页 "
                                    "(仅本次会话, 不写入日志)")
            if warning:
                self.cloud_log_line(warning)
                self.set_status(warning)
            self._sync_tunnel_ui(message)
            self.cloud_log_line(message)
            if not warning:
                self.set_status(message)
            if on_ready is not None:
                on_ready()

        def failed(exc):
            self._sync_tunnel_ui()
            if on_failed is not None:
                on_failed(exc)
            else:
                messagebox.showerror(
                    "建立隧道失败",
                    f"SSH 隧道建立失败:\n{exc}\n\n"
                    "请检查云端页的主机/端口/密码 (或私钥), "
                    "确认实例正在运行后点「一键建立隧道」重试。")

        self.run_async("建立 SSH 隧道", work, on_done=done, on_error=failed)

    def _fetch_token_then(self, continue_fn) -> None:
        """Token field empty but tunnel up: fetch it, then continue.

        Fetch failure is non-fatal (the action may still work with a
        manually filled token / no-token server) but is surfaced.
        """
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        install_dir = self.cloud_install_dir.get()

        def done(token):
            if token:
                self.server_token.set(token)
                self.cloud_log_line("已自动读取云端令牌并填入变声页 "
                                    "(仅本次会话, 不写入日志)")
            continue_fn()

        def failed(exc):
            warning = (f"自动读取云端令牌失败: {exc} "
                       "(可手动填写令牌, 或重新一键部署)")
            self.cloud_log_line(warning)
            self.set_status(warning)
            continue_fn()

        self.run_async("读取云端令牌",
                       lambda: cloud_mod.fetch_token(install_dir, **kwargs),
                       on_done=done, on_error=failed)

    def _ensure_tunnel_then(self, label: str, continue_fn) -> None:
        """Gate for cloud actions: auto-tunnel first, then continue.

        Loopback target + inactive tunnel -> establish it (fetching the
        token too when empty) and run ``continue_fn`` automatically.
        Non-loopback targets connect directly, as before.
        """
        try:
            host, _port = self._server_address()
        except ClientError as exc:
            messagebox.showerror(label, str(exc))
            return
        if cloud_mod.needs_tunnel(host, self._tunnel_active()):
            self._start_tunnel_async(on_ready=continue_fn)
        elif cloud_mod.is_loopback_host(host) \
                and not self.server_token.get().strip():
            self._fetch_token_then(continue_fn)
        else:
            continue_fn()

    def _run_cloud_action(self, label: str, work, on_done=None,
                          on_error_extra=None, _retried: bool = False) -> None:
        """run_async for cloud actions with friendly failure handling.

        Connection-refused on loopback without a tunnel offers
        建立隧道并重试 (once); other failures show the friendly
        translation instead of a bare WinError 10061.
        """
        def handle_error(exc):
            try:
                host, port = self._server_address()
            except ClientError:
                host, port = "127.0.0.1", 8765
            if not _retried and cloud_mod.is_connection_refused(exc) \
                    and cloud_mod.needs_tunnel(host, self._tunnel_active()):
                message = cloud_mod.friendly_connection_error(
                    host, port, exc, tunnel_active=False)
                if messagebox.askyesno(
                        "连接失败",
                        message + "\n\n是否现在建立隧道并重试?"):
                    self._ensure_tunnel_then(
                        label,
                        lambda: self._run_cloud_action(
                            label, work, on_done, on_error_extra,
                            _retried=True))
                    return
            if on_error_extra is not None:
                on_error_extra()
            if cloud_mod.is_connection_refused(exc):
                messagebox.showerror(
                    f"{label}失败",
                    cloud_mod.friendly_connection_error(
                        host, port, exc,
                        tunnel_active=self._tunnel_active()))
            else:
                messagebox.showerror(f"{label}失败", f"{label}失败:\n{exc}")

        self.run_async(label, work, on_done=on_done, on_error=handle_error)

    def test_connection(self) -> None:
        def work():
            host, port = self._server_address()
            tcp_ms = test_tcp_connection(host, port)
            probe = self._make_client()
            try:
                ready = probe.connect(timeout=8.0)
            finally:
                probe.disconnect()
            return tcp_ms, ready

        def done(result):
            tcp_ms, ready = result
            self.set_status(
                f"连接成功: TCP {tcp_ms:.0f} ms, 引擎 {ready.get('engine', '?')}, "
                f"云端模型 {len(ready.get('models', []))} 个")
            if self._warn_if_passthrough(ready):
                return
            messagebox.showinfo(
                "测试连接",
                f"连接成功!\nTCP 建连: {tcp_ms:.0f} ms\n"
                f"服务端版本: {ready.get('server_version', '?')}\n"
                f"引擎: {ready.get('engine', '?')}\n"
                f"云端模型: {len(ready.get('models', []))} 个")

        self._ensure_tunnel_then(
            "测试连接",
            lambda: self._run_cloud_action("测试连接", work, on_done=done))

    # -------------------------------------------------------------- config
    def current_params(self) -> dict:
        params = {key: var.get() for key, var in self.param_vars.items()}
        params["f0_method"] = self.f0_method.get()
        return clamp_params(params)

    def current_server_config(self) -> dict:
        return build_server_config(
            self.current_params(), extensions=dict(EXTENSIONS),
            articulation_enabled=bool(self.articulation_enabled.get()))

    def _gather_config(self) -> dict:
        # NOTE: server_token / cloud_password / autodl_token are session
        # secrets and are deliberately NOT gathered here.
        return {
            "server_host": self.server_host.get(),
            "server_port": int(self.server_port.get() or 8765),
            "mic_device": self.mic_choice.get(),
            "output_device": self.output_choice.get(),
            "wasapi_exclusive": bool(self.wasapi_exclusive.get()),
            "articulation_enabled": bool(self.articulation_enabled.get()),
            "local_models_dir": self.local_models_dir.get(),
            "cloud_host": self.cloud_host.get(),
            "cloud_port": int(self.cloud_port.get() or 22),
            "cloud_user": self.cloud_user.get(),
            "cloud_key_path": self.cloud_key_path.get(),
            "cloud_install_dir": self.cloud_install_dir.get(),
            "cloud_preset": cloud_mod.normalize_cloud_preset(
                self.cloud_preset.get()),
            "cloud_package_url": self.cloud_package_url.get().strip(),
            "cloud_env_pack_url": self.cloud_env_pack_url.get().strip(),
            "gpu_type": normalize_gpu_type(self.gpu_type.get()),
            "tunnel_local_port": int(self.server_port.get() or 8765),
            "autodl_endpoint": self.autodl_endpoint.get(),
            "params": self.current_params(),
        }

    def save_config_ui(self, path=None) -> None:
        try:
            saved = save_config(self._gather_config(), path)
        except (OSError, ValueError) as exc:
            messagebox.showerror("保存配置失败", str(exc))
            return
        self.set_status(f"配置已保存到 {saved} (不含令牌/密码)")

    def load_config_ui(self, path=None) -> None:
        if path is None:
            path = filedialog.askopenfilename(
                title="载入配置", initialdir=str(default_config_path().parent),
                filetypes=[("JSON 配置", "*.json"), ("所有文件", "*.*")])
            if not path:
                return
        cfg = load_config(Path(path))
        self.config_data = cfg
        self.server_host.set(str(cfg.get("server_host", "127.0.0.1")))
        self.server_port.set(str(cfg.get("server_port", 8765)))
        self.mic_choice.set(str(cfg.get("mic_device", "")))
        self.output_choice.set(str(cfg.get("output_device", "")))
        self.wasapi_exclusive.set(bool(cfg.get("wasapi_exclusive", False)))
        self.articulation_enabled.set(
            bool(cfg.get("articulation_enabled", False)))
        self.local_models_dir.set(str(cfg.get("local_models_dir", "")))
        self.cloud_host.set(str(cfg.get("cloud_host", "")))
        self.cloud_port.set(str(cfg.get("cloud_port", 22)))
        self.cloud_user.set(str(cfg.get("cloud_user", "root")))
        self.cloud_key_path.set(str(cfg.get("cloud_key_path", "")))
        self.cloud_install_dir.set(str(cfg.get("cloud_install_dir", "")))
        # Restore preset + package URL without overwriting other
        # saved fields; only the hint text follows the preset.
        self._applying_cloud_preset = True
        try:
            self.cloud_preset.set(cloud_mod.normalize_cloud_preset(
                cfg.get("cloud_preset")))
            self.gpu_type.set(normalize_gpu_type(cfg.get("gpu_type")))
            saved_url = cfg.get("cloud_package_url", "")
            self.cloud_package_url.set(cloud_mod.migrate_package_url(
                saved_url, self.gpu_type.get()))
            _saved_env = cfg.get("cloud_env_pack_url")
            self.cloud_env_pack_url.set(cloud_mod.migrate_env_pack_url(
                _saved_env, self.gpu_type.get()))
            _preset = cloud_mod.preset_defaults(
                self.cloud_preset.get(), self.gpu_type.get())
            self.cloud_preset_hint.set(
                _preset["ssh_hint"] + "\n" + _preset["image_hint"])
        finally:
            self._applying_cloud_preset = False
        self._package_url_edited = cloud_mod.package_url_is_custom(
            saved_url)
        self._env_pack_url_edited = cloud_mod.env_pack_url_is_custom(
            _saved_env)
        self._last_cloud_preset = self.cloud_preset.get()
        self._update_gpu_package_info()
        self.autodl_endpoint.set(str(cfg.get("autodl_endpoint", "")))
        params = clamp_params(cfg.get("params", {}))
        for key, var in self.param_vars.items():
            var.set(float(params[key]))
        self.f0_method.set(params["f0_method"])
        self.refresh_devices(silent=True)
        self.refresh_model_list()
        self.set_status(f"配置已载入: {path} (令牌/密码需重新填写)")

    # ------------------------------------------------------- latency / ping
    def _ping_tick(self) -> None:
        if self.client is not None and self.client.connected \
                and not self._ping_inflight:
            self._ping_inflight = True

            def work():
                try:
                    self.client.ping()
                except Exception:
                    pass
                finally:
                    self._ping_inflight = False
                    self.ui_queue.put(("call", self._update_latency_panel))

            threading.Thread(target=work, daemon=True).start()
        self.after(2000, self._ping_tick)

    def _note_dropped(self, count: int = 1) -> None:
        if count > 0:
            self.dropped_blocks += count
            self._recent_drops.add(time.monotonic(), count)

    def _note_underrun(self, now: float) -> None:
        self.underruns += 1
        self._recent_underruns.add(now)
        self._jitter.note_underrun(now)

    def _reset_drop_counters(self) -> None:
        self.dropped_blocks = 0
        self.underruns = 0
        self._recent_drops.reset()
        self._recent_underruns.reset()

    def _update_latency_panel(self) -> None:
        rtt = self.client.last_rtt_ms if self.client else None
        inference = self.last_inference_ms
        with self._out_lock:
            buffer_bytes = len(self._out_buffer)
        buffer_ms = buffer_bytes / 2 / max(self._out_rate, 1) * 1000.0
        sample_ms = float(self.param_vars["sample_length"].get()) * 1000.0
        self.latency_vars["rtt"].set(f"{rtt:.0f} ms" if rtt is not None else "—")
        self.latency_vars["inference"].set(
            f"{inference:.1f} ms" if inference is not None else "—")
        self.latency_vars["buffer"].set(f"{buffer_ms:.0f} ms" if self.audio_active else "—")
        now = time.monotonic()
        self.latency_vars["drops"].set(
            f"{self.dropped_blocks}/{self.underruns}"
            f"（近1分钟 {self._recent_drops.count(now)}"
            f"/{self._recent_underruns.count(now)}）")
        if rtt is not None and inference is not None:
            e2e = sample_ms + rtt + inference + buffer_ms
            self.latency_vars["e2e"].set(f"≈{e2e:.0f} ms")
        else:
            self.latency_vars["e2e"].set("—")
        labels = getattr(self, "_latency_value_labels", {})
        if "rtt" in labels:
            labels["rtt"].configure(text_color=(
                RED if (rtt or 0) > 300 else AMBER if (rtt or 0) > 150 else C_TEXT))
        if "drops" in labels:
            recent = (self._recent_drops.count(now)
                      + self._recent_underruns.count(now))
            labels["drops"].configure(text_color=(
                RED if recent > 10 else AMBER if recent > 0 else C_TEXT))
        if "e2e" in labels and rtt is not None and inference is not None:
            labels["e2e"].configure(text_color=(
                AMBER if sample_ms + rtt + inference + buffer_ms > 1000 else C_TEXT))

    # ------------------------------------------------------------- streaming
    def toggle_streaming(self) -> None:
        if self.streaming:
            self._stop_streaming()
            return
        # Auto-establish the SSH tunnel first when needed, then start.
        self._ensure_tunnel_then("开始变声", self._start_streaming)

    def _start_streaming(self) -> None:
        self.start_button.configure(state="disabled")

        def work():
            client = self._ensure_client()
            models = client.request_models()
            return client.ready_info, models

        def done(result):
            ready, models = result
            self._set_remote_models(models)
            self.streaming = True
            self._passthrough_warned = self._warn_if_passthrough(ready)
            self.start_button.configure(state="normal", text="■ 停止变声")
            missing = self._start_audio()
            if missing:
                self.set_status(
                    f"已连接云端 (引擎 {ready.get('engine', '?')}), 但音频未启动: {missing}")
                messagebox.showwarning(
                    "已连接, 音频未启动",
                    f"与云端的连接和参数下发已成功, 但本地音频无法启动:\n\n{missing}\n\n"
                    "连接保持中, 可继续测试延迟/模型; 修复后停止并重新开始变声。")
            else:
                self.set_status("变声中… 麦克风音频正在经云端处理后播放")

        def failed(_result=None):
            self.start_button.configure(state="normal")

        self._run_cloud_action("开始变声 (连接云端)", work, on_done=done,
                               on_error_extra=failed)

    def _start_audio(self, preserve_state: bool = False) -> str:
        """Start mic->server->speaker. Returns '' or what's missing."""
        if sd is None:
            return ("未安装 sounddevice (pip install sounddevice)。\n"
                    "没有它无法采集麦克风/播放输出, 但连接、模型与参数功能不受影响。")
        if np is None:
            return "未安装 numpy (pip install numpy), 无法处理音频采样。"
        self.refresh_devices(silent=True)
        mic = self._selected_device(self.input_devices, self.mic_choice.get())
        out = self._selected_device(self.output_devices, self.output_choice.get())
        if mic is None:
            return "未发现麦克风输入设备, 请检查设备连接后点「刷新设备」。"
        if out is None:
            return "未发现音频输出设备, 请检查设备连接后点「刷新设备」。"
        in_rate = mic["default_samplerate"] or SAMPLE_RATE
        self._out_rate = out["default_samplerate"] or SAMPLE_RATE
        block = streaming_input_blocksize(
            in_rate, float(self.param_vars["sample_length"].get()))
        # WASAPI exclusive settings are only valid for WASAPI hostapi
        # devices; passing them to MME/DirectSound raises PaErrorCode
        # -9984 (incompatible host API stream info).  Apply per device.
        def _extra_for(dev):
            if (self.wasapi_exclusive.get()
                    and "WASAPI" in str(dev.get("hostapi", "")).upper()
                    and hasattr(sd, "WasapiSettings")):
                return sd.WasapiSettings(exclusive=True)
            return None
        extra_out = _extra_for(out)
        extra_in = _extra_for(mic)
        if self.wasapi_exclusive.get() and extra_out is None and extra_in is None:
            self.set_status("WASAPI 独占已忽略: 当前设备不是 WASAPI 版, "
                            "请选择带 (Windows WASAPI) 的设备后再开启独占")
        self._reset_drop_counters()
        self._last_out_sample = 0
        self._underrun_active = False
        self._audio_started_at = time.monotonic()
        self._playback_gate.reset()
        if not preserve_state:
            # Fresh user start.  A watchdog hard restart preserves
            # the adaptive jitter target (frequent underruns already
            # earned a bigger cushion) and watchdog escalation.
            self._jitter.reset()
            self._watchdog.reset()
            self._hard_retry_at = None
        self._last_audio_out_at = self._audio_started_at
        self._last_mic_send_at = None
        self._audio_generation += 1
        generation = self._audio_generation
        raise_process_priority()
        with self._out_lock:
            self._out_buffer.clear()
        while True:  # never replay stale mic audio from a prior session
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                break
        try:
            # Small blocksize + low latency: blocksize=0 lets MME pick
            # a large default buffer, adding hundreds of ms.
            try:
                self._out_stream = sd.RawOutputStream(
                    samplerate=self._out_rate, blocksize=OUTPUT_BLOCKSIZE,
                    device=out["index"], channels=1, dtype="int16",
                    callback=self._output_callback, latency="low",
                    extra_settings=extra_out)
            except Exception:
                self._out_stream = sd.RawOutputStream(
                    samplerate=self._out_rate, blocksize=OUTPUT_BLOCKSIZE,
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
            self._stop_audio()
            hint = ""
            if self.wasapi_exclusive.get():
                hint = "\n提示: 已开启 WASAPI 独占, 可关闭后重试。"
            return f"音频设备打开失败: {exc}{hint}"
        self.audio_active = True
        self._send_thread = threading.Thread(
            target=lambda: self._audio_send_loop(generation),
            daemon=True, name="rvc-audio-send")
        self._send_thread.start()
        return ""

    def _input_callback(self, data, in_rate: int, status) -> None:
        # PortAudio callback: copy + enqueue only.  soxr resampling
        # here blocks the audio thread and causes dropouts when the
        # window loses focus / CPU spikes; the send loop does it.
        if status:
            self._note_dropped(1)
        self._note_dropped(put_drop_oldest(
            self._send_queue, (bytes(data), in_rate)))

    def _audio_send_loop(self, generation: int) -> None:
        set_mmcss_pro_audio()
        while (self.audio_active and generation == self._audio_generation
               and self.client is not None and self.client.connected):
            try:
                raw_pcm, in_rate = self._send_queue.get(timeout=0.5)
            except queue.Empty:
                continue
            pcm = resample_int16(raw_pcm, in_rate, WIRE_IN_RATE)
            self._audio_seq += 1
            try:
                self.client.send_audio(pcm, self._audio_seq, WIRE_IN_RATE)
                self._last_mic_send_at = time.monotonic()
            except Exception:
                break

    def _on_audio_out(self, meta: dict, pcm: bytes) -> None:
        """Receiver-thread callback: enqueue processed audio for playback."""
        if not self._mmcss_receiver_done:
            self._mmcss_receiver_done = True
            set_mmcss_pro_audio()
        self._last_audio_out_at = time.monotonic()
        if meta.get("inference_ms") is not None:
            self.last_inference_ms = float(meta["inference_ms"])
        volume = float(self.param_vars["local_output_volume"].get())
        if np is not None and volume != 1.0 and pcm:
            samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
            pcm = (np.clip(samples * volume, -32768, 32767)).astype("<i2").tobytes()
        pcm = resample_int16(pcm, audio_out_rate(meta), self._out_rate)
        if self._out_rate > 0:
            # Arrival burst size drives the trim ceiling headroom.
            self._jitter.set_block_ms(
                len(pcm) / 2 / self._out_rate * 1000.0)
        with self._out_lock:
            buffered_ahead_ms = (
                len(self._out_buffer) / 2 / self._out_rate * 1000.0
                if self._out_rate > 0 else 0.0)
            # Jitter buffer: adaptive target (300-500 ms, at least
            # one block), hard-trim oldest audio beyond the
            # block-aware ceiling rather than playing seconds late.
            self._out_buffer.extend(pcm)
            # Phase-1 timing only; playback behaviour unchanged.
            note = getattr(self.client, "note_playback_enqueue", None)
            if callable(note):
                note(meta.get("seq"), buffered_ahead_ms)
            if trim_playback_buffer(self._out_buffer, self._out_rate,
                                    target_ms=self._jitter.target_ms,
                                    max_ms=self._jitter.max_ms):
                self._note_dropped(1)

    def _output_callback(self, outdata, frames, _time_info, status) -> None:
        needed = frames * 2
        now = time.monotonic()
        self._jitter.poll(now)
        with self._out_lock:
            buffered = len(self._out_buffer)
            play = self._playback_gate.decide(buffered, self._out_rate, now)
            if play:
                chunk = bytes(self._out_buffer[:needed])
                del self._out_buffer[:needed]
            else:
                chunk = b""
        if not play:
            if self._playback_gate.primed:
                # Buffer empty but not yet severe enough to re-prime:
                # a real underrun.
                self._note_underrun(now)
            # Else priming (start / severe dropout): silence, not an
            # underrun, until the cushion refills.
            self._underrun_active = True
            self._last_out_sample = 0
            outdata[:] = b"\x00" * needed
            return
        if len(chunk) < needed:
            self._note_underrun(now)
            missing_frames = (needed - len(chunk)) // 2
            chunk += decay_tail_pcm(self._last_out_sample,
                                    missing_frames, self._out_rate)
            self._underrun_active = True
        elif self._underrun_active:
            chunk = fade_in_pcm(chunk, self._out_rate)
            self._underrun_active = False
        if len(chunk) >= 2 and np is not None:
            self._last_out_sample = int(
                np.frombuffer(chunk[-2:], dtype="<i2")[0])
        outdata[:] = chunk[:needed].ljust(needed, b"\x00")

    def _stop_audio(self) -> None:
        self.audio_active = False
        self._audio_generation += 1
        for stream in (self._in_stream, self._out_stream):
            if stream is not None:
                try:
                    stream.stop()
                    stream.close()
                except Exception:
                    pass
        self._in_stream = None
        self._out_stream = None
        with self._out_lock:
            self._out_buffer.clear()

    # ------------------------------------------- underrun watchdog
    def _watchdog_tick(self) -> None:
        """500 ms UI-thread tick: detect wedged audio, auto-recover.

        Never runs in an audio callback.  Recovery keeps the cloud
        connection and selected model; only local stream/buffer
        state is resynced (what stop/start used to fix by hand).
        """
        try:
            now = time.monotonic()
            if (self._hard_retry_at is not None and self.streaming
                    and not self.audio_active
                    and now >= self._hard_retry_at
                    and not self._recovery_in_progress):
                self._hard_retry_at = None
                self._recover_audio("hard", retry=True)
            elif self.streaming and self.audio_active \
                    and not self._recovery_in_progress:
                with self._out_lock:
                    buffer_bytes = len(self._out_buffer)
                buffer_ms = (buffer_bytes / 2
                             / max(self._out_rate, 1) * 1000.0)
                out_age = (now - self._last_audio_out_at
                           if self._last_audio_out_at is not None
                           else None)
                mic_age = (now - self._last_mic_send_at
                           if self._last_mic_send_at is not None
                           else None)
                action = self._watchdog.tick(
                    now, self.underruns, self.dropped_blocks,
                    buffer_ms, out_age, True,
                    last_mic_send_age_s=mic_age,
                    rtt_ms=(self.client.last_rtt_ms
                            if self.client is not None else None))
                if action:
                    self._recover_audio(action)
        except Exception as exc:  # watchdog must never crash the app
            self.set_status(f"欠载看门狗异常 (已忽略): {exc}")
        finally:
            self.after(500, self._watchdog_tick)

    def _clear_send_queue(self) -> None:
        while True:
            try:
                self._send_queue.get_nowait()
            except queue.Empty:
                break

    def _recover_audio(self, action: str, retry: bool = False) -> None:
        """Adapt / soft resync / hard restart; session untouched.

        "adapt" (burst with audio still buffered) only raises the
        jitter target: clearing a healthy buffer mid-speech was
        itself the audible cutout in the game/alt-tab report.
        """
        if self._recovery_in_progress:
            return
        self._recovery_in_progress = True
        try:
            if action == "adapt":
                target = self._jitter.step_up(time.monotonic())
                self._reset_drop_counters()
                self._update_latency_panel()
                cause = ("网络往返抖动"
                         if self._watchdog.last_trigger_reason == "rtt"
                         else "丢块/欠载增多")
                self.set_status(
                    f"检测到{cause}, 已自动增大播放缓冲至 "
                    f"{target} ms (不清缓冲, 不中断声音), "
                    "丢块/欠载计数已复位")
                return
            if action == "hard":
                self._stop_audio()
                error = self._start_audio(preserve_state=True)
                if error:
                    self.set_status(
                        f"欠载自动恢复失败 (硬重启): {error} "
                        "连接与模型保持, 稍后自动重试一次")
                    self.cloud_log_line(
                        f"欠载看门狗硬重启失败: {error}")
                    if not retry:
                        self._hard_retry_at = (
                            time.monotonic()
                            + UnderrunWatchdog.COOLDOWN_SEC)
                    return
            else:
                with self._out_lock:
                    self._out_buffer.clear()
                self._playback_gate.reset()
                self._clear_send_queue()
                self._last_out_sample = 0
                self._underrun_active = False
                # Judge stall from now, not from before the wedge.
                self._last_audio_out_at = time.monotonic()
            # User-visible 复位: counters restart from zero.
            self._reset_drop_counters()
            self._update_latency_panel()
            self.set_status(
                f"检测到欠载异常, 已自动恢复 "
                f"({'硬重启音频流' if action == 'hard' else '软同步缓冲'}, "
                f"第 {self._watchdog.recovery_count} 次), "
                "丢块/欠载计数已复位")
        except Exception as exc:  # log, never crash the session
            self.set_status(f"欠载自动恢复异常 (连接保持): {exc}")
            try:
                self.cloud_log_line(f"欠载看门狗恢复异常: {exc}")
            except Exception:
                pass
        finally:
            self._recovery_in_progress = False

    def _stop_streaming_ui(self) -> None:
        self.streaming = False
        self._stop_audio()
        self.start_button.configure(state="normal", text="▶ 开始变声")

    def _stop_streaming(self) -> None:
        self._stop_streaming_ui()
        if self.client is not None:
            client, self.client = self.client, None
            threading.Thread(target=client.disconnect, daemon=True).start()
        self.set_status("已停止变声并断开连接")

    # ------------------------------------------------------------ 参数 page
    def _build_params_page(self, page) -> None:
        presets = self._section(
            page, "预设",
            "只调整采样 / 流式相关参数, 不改变音调等音色参数; "
            "自动调优按当前网络往返延迟选择。修改后自动下发并保存。")
        grid = ctk.CTkFrame(presets, fg_color="transparent")
        grid.pack(fill="x", pady=4)
        self._preset_buttons = {}
        for idx, name in enumerate(PRESET_NAMES):
            btn = ctk.CTkButton(
                grid, text=name, height=44, corner_radius=12,
                fg_color=C_CARD2, hover_color=C_INPUT, text_color=C_TEXT,
                font=self._font(13), border_width=1, border_color=C_BORDER,
                command=lambda n=name: self.apply_preset_ui(n))
            btn.grid(row=idx // 4, column=idx % 4, padx=5, pady=5,
                     sticky="ew")
            self._preset_buttons[name] = btn
        for col in range(4):
            grid.columnconfigure(col, weight=1)

        card = ctk.CTkFrame(page, fg_color=C_CARD, corner_radius=16,
                            border_width=1, border_color=C_BORDER)
        card.pack(fill="x", expand=True, padx=24, pady=(0, 24))
        tabview = ctk.CTkTabview(
            card, height=820, corner_radius=14, fg_color=C_CARD,
            segmented_button_fg_color=C_INPUT,
            segmented_button_selected_color=C_PINK,
            segmented_button_selected_hover_color=C_PINK_HOVER,
            segmented_button_unselected_color=C_INPUT,
            segmented_button_unselected_hover_color=C_CARD2,
            text_color=C_TEXT)
        tabview.pack(fill="both", expand=True, padx=14, pady=14)
        tabs = {}
        for key, label in (("basic", "基础"), ("rvc", "RVC参数"),
                           ("streaming", "流式高级")):
            tabs[key] = tabview.add(label)
        self._param_tabview = tabview
        self.param_notebook = _TabAdapter(tabview, ["基础", "RVC参数", "流式高级"])
        for definition in PARAM_DEFS:
            self._param_row(tabs[definition["page"]], definition)
        row = self._row(tabs["basic"], pady=8)
        left = ctk.CTkFrame(row, fg_color="transparent", width=300, height=54)
        left.pack(side="left")
        left.pack_propagate(False)
        self._label(left, "音高算法", bold=True).pack(anchor="w")
        self._label(left, "pm 快 / rmvpe 均衡 / fcpe 新 (由云端引擎解释)",
                    muted=True, size=11).pack(anchor="w")
        self._combo(row, self.f0_method, F0_METHODS).pack(
            side="left", padx=16)

    def _param_row(self, parent, definition: dict) -> None:
        row = ctk.CTkFrame(parent, fg_color="transparent")
        row.pack(fill="x", padx=8, pady=7)
        left = ctk.CTkFrame(row, fg_color="transparent", width=300, height=54)
        left.pack(side="left")
        left.pack_propagate(False)
        self._label(left, definition["label"], bold=True).pack(anchor="w")
        ctk.CTkLabel(left, text=definition["desc"], font=self._font(11),
                     text_color=C_MUTED, wraplength=285,
                     justify="left", anchor="w").pack(anchor="w")
        var = self.param_vars[definition["key"]]
        steps = max(1, int(round(
            (definition["max"] - definition["min"]) / definition["step"])))
        slider = ctk.CTkSlider(
            row, from_=definition["min"], to=definition["max"],
            number_of_steps=steps, variable=var, height=20,
            progress_color=C_PINK, button_color=C_PINK,
            button_hover_color=C_PINK_HOVER, fg_color=C_INPUT)
        slider.pack(side="left", fill="x", expand=True, padx=16)
        text_var = tk.StringVar(value=f"{var.get():g}")
        entry = ctk.CTkEntry(
            row, textvariable=text_var, width=92, height=38,
            corner_radius=10, fg_color=C_INPUT, border_color=C_BORDER,
            text_color=C_TEXT, font=self._font(12), justify="center")
        entry.pack(side="left")
        self._label(row, definition["unit"], muted=True).pack(
            side="left", padx=(8, 0))

        def _sync_text(*_a):
            if self.focus_get() is not entry:
                text_var.set(f"{var.get():g}")

        def _commit(_event=None):
            try:
                value = float(text_var.get())
            except ValueError:
                text_var.set(f"{var.get():g}")
                return
            var.set(min(definition["max"], max(definition["min"], value)))
            text_var.set(f"{var.get():g}")

        var.trace_add("write", _sync_text)
        entry.bind("<Return>", _commit)
        entry.bind("<FocusOut>", _commit)

    def apply_preset_ui(self, name: str) -> None:
        rtt = self.client.last_rtt_ms if self.client else None
        params = apply_preset(self.current_params(), name, rtt_ms=rtt)
        for key, var in self.param_vars.items():
            if key in params:
                var.set(float(params[key]))
        chosen = preset_for_latency(rtt) if name == "自动调优" else name
        for preset_name, btn in getattr(self, "_preset_buttons", {}).items():
            active = preset_name == name
            btn.configure(fg_color=C_PINK if active else C_CARD2,
                          text_color="#ffffff" if active else C_TEXT,
                          border_color=C_PINK if active else C_BORDER)
        self.set_status(f"已应用预设「{chosen}」" +
                        (f" (往返 {rtt:.0f} ms)" if name == "自动调优" and rtt else ""))

    def _on_param_changed(self) -> None:
        """Debounce: persist locally and push CONFIG when connected."""
        if self._debounce_id is not None:
            try:
                self.after_cancel(self._debounce_id)
            except tk.TclError:
                pass
        self._debounce_id = self.after(400, self._flush_param_change)

    def _flush_param_change(self) -> None:
        self._debounce_id = None
        try:
            save_config(self._gather_config())
        except (OSError, ValueError):
            pass
        if self.client is not None and self.client.connected:
            config = self.current_server_config()

            def work():
                try:
                    self.client.send_config(config)
                    self.ui_queue.put(("status", "参数已下发云端"))
                except Exception as exc:
                    self.ui_queue.put(("status", f"参数下发失败: {exc}"))

            threading.Thread(target=work, daemon=True).start()

    # ------------------------------------------------------------ 云端 page
    def _update_gpu_package_info(self) -> None:
        url = ""
        if hasattr(self, "cloud_package_url"):
            url = self.cloud_package_url.get().strip()
        try:
            package = cloud_mod.package_from_url(url, self.gpu_type.get())
        except cloud_mod.CloudError as exc:
            self.gpu_package_info.set(f"RVC 包链接配置有误: {exc}")
            return
        self.gpu_package_info.set(
            f"一键部署将在服务器上下载 RVC 包 {package['filename']}"
            " 并解压到远程工作目录 (断点续传, 自动识别 RVC 根目录)。")

    def _on_gpu_type_changed(self) -> None:
        # Internal package/env-pack links follow the GPU type
        # (incl. 自定义配置), unless a custom saved link is in use.
        self._applying_cloud_preset = True
        try:
            if (not getattr(self, "_package_url_edited", False)
                    and hasattr(self, "cloud_package_url")):
                self.cloud_package_url.set(
                    cloud_mod.package_for_gpu_type(
                        self.gpu_type.get())["url"])
            if (not getattr(self, "_env_pack_url_edited", False)
                    and hasattr(self, "cloud_env_pack_url")):
                self.cloud_env_pack_url.set(
                    cloud_mod.env_pack_url_for_gpu_type(
                        self.gpu_type.get()))
        finally:
            self._applying_cloud_preset = False
        self._update_gpu_package_info()

    def _on_package_url_changed(self) -> None:
        if not getattr(self, "_applying_cloud_preset", False):
            self._package_url_edited = True
        self._update_gpu_package_info()

    def _on_env_pack_url_changed(self) -> None:
        if not getattr(self, "_applying_cloud_preset", False):
            self._env_pack_url_edited = True

    def _apply_cloud_preset(self, preset: str) -> None:
        """Apply a provider preset: hints/defaults only, never clears.

        User-entered SSH host/port/username/password/login command/
        private key survive every preset switch (including 自定义配置);
        work directory and package URL only follow the new default
        when they still hold a preset/GPU default, not a manual edit.
        See cloud.apply_preset_to_fields.  Blocked while deploying so
        the running deployment's state cannot be confused.
        """
        if getattr(self, "_deploy_running", False):
            # Radio buttons are disabled during deploy; this guards
            # programmatic calls.  Restore the running preset.
            self.cloud_preset.set(self._last_cloud_preset)
            self.set_status("正在一键部署, 部署期间不能切换预设")
            return
        current = {
            "cloud_host": self.cloud_host.get(),
            "cloud_port": self.cloud_port.get(),
            "cloud_user": self.cloud_user.get(),
            "cloud_password": self.cloud_password.get(),
            "cloud_key_path": self.cloud_key_path.get(),
            "ssh_command": self.ssh_command.get(),
            "cloud_install_dir": self.cloud_install_dir.get(),
            "cloud_package_url": self.cloud_package_url.get(),
            "cloud_env_pack_url": self.cloud_env_pack_url.get(),
        }
        # Only genuinely custom links are preserved; known defaults
        # (incl. legacy .zip) migrate to the current .7z default.
        url_edited = bool(
            self._package_url_edited
            and cloud_mod.package_url_is_custom(
                current["cloud_package_url"]))
        env_edited = bool(
            self._env_pack_url_edited
            and cloud_mod.env_pack_url_is_custom(
                current["cloud_env_pack_url"]))
        merged = cloud_mod.apply_preset_to_fields(
            current, preset, self.gpu_type.get(),
            previous_preset=self._last_cloud_preset,
            package_url_edited=url_edited,
            env_pack_url_edited=env_edited)
        self._applying_cloud_preset = True
        try:
            self.cloud_preset.set(merged["preset"])
            self.cloud_host.set(merged["cloud_host"])
            self.cloud_port.set(merged["cloud_port"])
            self.cloud_user.set(merged["cloud_user"])
            self.cloud_password.set(merged["cloud_password"])
            self.cloud_key_path.set(merged["cloud_key_path"])
            self.ssh_command.set(merged["ssh_command"])
            self.cloud_install_dir.set(merged["cloud_install_dir"])
            self.cloud_package_url.set(merged["cloud_package_url"])
            self.cloud_env_pack_url.set(merged["cloud_env_pack_url"])
            self.cloud_preset_hint.set(
                merged["ssh_hint"] + "\n" + merged["image_hint"])
        finally:
            self._applying_cloud_preset = False
        self._last_cloud_preset = merged["preset"]
        self._package_url_edited = url_edited
        self._env_pack_url_edited = env_edited
        self._update_gpu_package_info()
        self.cloud_log_line(
            f"已切换云端预设: {merged['preset']} "
            "(已填 SSH 信息保留, 仅更新提示/默认目录)")
        self.set_status(f"云端预设: {merged['preset']} (已填 SSH 信息保留)")

    def _build_cloud_page(self, page) -> None:
        ssh = self._section(page, "云服务器 (SSH)",
                            "预设只预填提示和默认值, 所有字段都可手动修改")
        row = self._row(ssh)
        self._label(row, "服务商预设", muted=True).pack(side="left")
        preset_seg = ctk.CTkSegmentedButton(
            row, values=list(cloud_mod.CLOUD_PRESETS), height=40,
            corner_radius=12, fg_color=C_INPUT, selected_color=C_PINK,
            selected_hover_color=C_PINK_HOVER, unselected_color=C_INPUT,
            unselected_hover_color=C_CARD2, text_color=C_TEXT,
            font=self._font(13), variable=self.cloud_preset,
            command=lambda p: self._apply_cloud_preset(p))
        preset_seg.pack(side="left", padx=16)
        self.cloud_preset_buttons = [preset_seg]
        self._muted(ssh, var=self.cloud_preset_hint)
        row = self._row(ssh)
        self._label(row, "SSH 地址", muted=True).pack(side="left")
        self._entry(row, self.cloud_host, width=340).pack(
            side="left", fill="x", expand=True, padx=(12, 16))
        self._label(row, "端口", muted=True).pack(side="left")
        self._entry(row, self.cloud_port, width=90).pack(
            side="left", padx=(12, 16))
        self._label(row, "用户名", muted=True).pack(side="left")
        self._entry(row, self.cloud_user, width=120).pack(side="left", padx=12)
        self._field(ssh, "密码", self.cloud_password, show="*")
        row = self._row(ssh)
        self._label(row, "私钥路径", muted=True).pack(side="left")
        self._entry(row, self.cloud_key_path, width=400).pack(
            side="left", fill="x", expand=True, padx=12)
        self._btn(row, "浏览", self._browse_key, width=90).pack(side="left")
        row = self._row(ssh)
        self._label(row, "登录指令", muted=True).pack(side="left")
        self._entry(row, self.ssh_command, width=400,
                    placeholder="ssh -p 端口 root@主机").pack(
                        side="left", fill="x", expand=True, padx=12)
        self._btn(row, "识别登录指令", self.recognize_ssh_command,
                  width=140).pack(side="left")
        row = self._row(ssh)
        self._label(row, "远程工作目录", muted=True).pack(side="left")
        self._entry(row, self.cloud_install_dir, width=400).pack(
            side="left", fill="x", expand=True, padx=12)
        self._btn(row, "测试连接并探测目录", self.cloud_probe_dir,
                  width=180).pack(side="left")
        self._muted(ssh, "RVC 包与环境包由客户端按显卡类型自动下载 "
                         "(普通 Nvidia 含预置环境包, 跳过 pip 装依赖; "
                         "50 系暂无环境包, 走 pip; 环境包失败会自动回退 "
                         "pip, 不会假装成功)。切换预设不会清空已填的 "
                         "SSH 地址/端口/用户名/密码/登录指令。密码仅保存在"
                         "本次会话内存中, 不写入配置文件; 未知主机密钥会"
                         "弹窗确认指纹后才信任。")

        gpu = self._section(page, "显卡类型与 RVC 包 (魔塔)")
        row = self._row(gpu)
        self._label(row, "显卡类型", muted=True).pack(side="left")
        ctk.CTkSegmentedButton(
            row, values=list(GPU_TYPES), height=40, corner_radius=12,
            fg_color=C_INPUT, selected_color=C_PINK,
            selected_hover_color=C_PINK_HOVER, unselected_color=C_INPUT,
            unselected_hover_color=C_CARD2, text_color=C_TEXT,
            font=self._font(13), variable=self.gpu_type).pack(
                side="left", padx=16)
        self._btn(row, "检测显卡", self.cloud_detect_gpu).pack(side="left")
        self._muted(gpu, var=self.gpu_package_info)
        self._muted(gpu, "普通 Nvidia 适用于 30/40 系 (含 4090D); 50 系适用于 "
                         "5060/5070/5080/5090。切换显卡类型会自动切换对应的"
                         "魔塔包。「检测显卡」通过 SSH 运行 nvidia-smi 并自动"
                         "选中推荐类型, 你仍可手动改选, 部署时以手动选择为准。")

        actions = self._section(page, "部署与服务")
        panel = ctk.CTkFrame(actions, fg_color=C_CARD2, corner_radius=14,
                             border_width=1, border_color=C_PINK)
        panel.pack(fill="x", pady=(4, 12))
        self.deploy_progress_panel = panel
        head = ctk.CTkFrame(panel, fg_color="transparent")
        head.pack(fill="x", padx=16, pady=(12, 4))
        self._label(head, "一键部署进度", bold=True, size=15).pack(side="left")
        ctk.CTkLabel(head, textvariable=self.deploy_elapsed_text,
                     font=self._font(11), text_color=C_MUTED).pack(side="right")
        ctk.CTkLabel(panel, textvariable=self.deploy_status_text,
                     font=self._font(12), text_color=C_TEXT,
                     wraplength=1000, justify="left", anchor="w").pack(
                         anchor="w", fill="x", padx=16, pady=(0, 8))
        self.deploy_progress_bar = ctk.CTkProgressBar(
            panel, mode="determinate", height=10, corner_radius=999,
            progress_color=C_PINK, fg_color=C_INPUT)
        self.deploy_progress_bar.set(0)
        self.deploy_progress_bar.pack(fill="x", padx=16, pady=(0, 10))
        self.deploy_log = ctk.CTkTextbox(
            panel, height=150, corner_radius=12, fg_color=C_INPUT,
            text_color=C_TEXT, font=ctk.CTkFont(family="Consolas", size=11),
            wrap="word")
        self.deploy_log.pack(fill="x", padx=16, pady=(0, 14))
        self.deploy_log.configure(state="disabled")
        grid = ctk.CTkFrame(actions, fg_color="transparent")
        grid.pack(fill="x", pady=4)
        buttons = [
            ("测试连接", self.cloud_test, "ghost"),
            ("一键部署并启动云端", self.cloud_deploy, "primary"),
            ("启动", lambda: self.cloud_service("start"), "ghost"),
            ("停止", lambda: self.cloud_service("stop"), "ghost"),
            ("重启", lambda: self.cloud_service("restart"), "ghost"),
            ("刷新状态", lambda: self.cloud_service("status"), "ghost"),
            ("环境修复", self.cloud_repair, "ghost"),
            ("下载日志", self.cloud_download_log, "ghost"),
            ("建立隧道", self.cloud_toggle_tunnel, "ghost"),
            ("删除部署", self.cloud_delete, "danger"),
        ]
        self.tunnel_button = None
        for idx, (text, cmd, kind) in enumerate(buttons):
            btn = self._btn(grid, text, cmd, kind=kind, width=180, height=44)
            btn.grid(row=idx // 5, column=idx % 5, padx=5, pady=5,
                     sticky="ew")
            if text == "建立隧道":
                self.tunnel_button = btn
            if text == "一键部署并启动云端":
                self.cloud_deploy_button = btn
        for col in range(5):
            grid.columnconfigure(col, weight=1)

        autodl = self._section(page, "AutoDL")
        self._field(autodl, "AutoDL Token", self.autodl_token, show="*")
        row = self._row(autodl)
        self._label(row, "余额接口 (可选)", muted=True).pack(side="left")
        self._entry(row, self.autodl_endpoint, width=400).pack(
            side="left", fill="x", expand=True, padx=12)
        self._btn(row, "查询余额", self.cloud_balance).pack(side="left")
        ctk.CTkLabel(autodl, textvariable=self.autodl_result,
                     font=self._font(12), text_color=C_TEXT).pack(
                         anchor="w", pady=4)
        self._muted(autodl, "说明: 本重构版不内置臆造的 AutoDL API。未填接口时"
                            "查询会明确提示, 请在 AutoDL 控制台查看余额; "
                            "Token 仅存会话内存。")

        notes = self._section(page, "注意事项")
        note_text = (
            "1. 推荐镜像环境: PyTorch 2.1.2 / Python 3.10 / Ubuntu 22.04 / "
            "CUDA 11.8。如果所选平台没有预装上述环境, 开机后执行: "
            "pip install torch==2.1.2+cu118 torchvision torchaudio "
            "--index-url https://download.pytorch.org/whl/cu118"
            "(注: 部分网络下 download.pytorch.org 可能很慢或超时, "
            "优先选预装该镜像的平台/镜像)。\n"
            "2. 2080Ti 等老卡可能因驱动不支持高版本 CUDA 导致无法开机, "
            "优先选 3090 / 4090。\n"
            "3. 不同服务商的 SSH 地址格式、默认工作目录可能不同, "
            "选预设后仍需核对并粘贴自己的实际信息; 预设只预填提示和默认值, "
            "SSH 与工作目录都可再手动修改。从魔塔拉取包的逻辑通用, 不依赖特定服务商。\n"
            "4. 云端服务默认只监听服务器自己的 127.0.0.1:8765, 本机靠 SSH 隧道访问; "
            "不要把服务端口直接暴露到公网。AutoDL 自定义服务端口 "
            "(如 6006/6008) 是 HTTP 映射, 不能承载本协议的裸 TCP, 所以必须走 SSH 隧道。"
            "隧道会自动建立: 一键部署成功后自动建, 变声页测试连接/上传模型/开始变声时"
            "也会自动建 (令牌为空时还会自动从云端 token.txt 读取), 无需手动操作; "
            "也可点变声页「一键建立隧道」。连接失败会提示「隧道未建立」并提供一键建立。\n"
            "5. 一键部署会: 检测显卡 (仅推荐, 手动选择为准)、上传 server/ 与 common/、"
            "在服务器上按显卡类型下载 RVC 包并解压、"
            "自动识别真正的 RVC 根目录 (infer+configs 或 infer/modules 特征, "
            "处理嵌套与直接根目录两种布局)、安装依赖 (普通 Nvidia 先下载"
            "预置 .venv 并导入验证, 失败自动回退 pip)、生成新令牌并启动服务; "
            "令牌与端口会自动填入变声页并自动建立隧道 (令牌仅本次会话)。\n"
            "6. 服务端会尝试加载 RVC 包的推理管线; 加载失败时自动回退直通处理, "
            "并在连接状态/统计中给出具体原因。\n"
            "7. 模型文件 (.pth/.index) 上传到云端 models 目录, 单文件上限 2GB, 带 SHA-256 校验。\n"
            "8. 删除部署会停止服务并清空远程工作目录 (含下载的 RVC 包与云端模型), 操作前请确认已备份。"
        )
        self._muted(notes, note_text)

        log_section = self._section(page, "云端日志")
        self.cloud_log = ctk.CTkTextbox(
            log_section, height=160, corner_radius=12, fg_color=C_INPUT,
            text_color=C_TEXT, font=ctk.CTkFont(family="Consolas", size=11),
            wrap="word")
        self.cloud_log.pack(fill="x", pady=4)
        self.cloud_log.configure(state="disabled")

    def _append_cloud_log(self, text: str) -> None:
        line = f"{time.strftime('%H:%M:%S')} {text}\n"
        if hasattr(self, "cloud_log"):
            self.cloud_log.configure(state="normal")
            self.cloud_log.insert("end", line)
            self.cloud_log.see("end")
            self.cloud_log.configure(state="disabled")
        # Mirror into the deploy progress panel while deploying, and
        # treat the latest log line as the current step.
        if getattr(self, "_deploy_running", False):
            self._deploy_step = str(text)
            self.deploy_status_text.set(f"正在一键部署… {text}")
            if self.deploy_log is not None:
                self.deploy_log.configure(state="normal")
                self.deploy_log.insert("end", line)
                self.deploy_log.see("end")
                self.deploy_log.configure(state="disabled")
            self._refresh_deploy_status_corner()

    def cloud_log_line(self, text: str) -> None:
        self.ui_queue.put(("log", text))

    # ------------------------------------------------ deploy progress
    def _deploy_elapsed(self) -> str:
        if not self._deploy_started_at:
            return ""
        secs = max(0, int(time.monotonic() - self._deploy_started_at))
        return f"已用 {secs // 60:02d}:{secs % 60:02d}"

    def _refresh_deploy_status_corner(self) -> None:
        if not self._deploy_running:
            return
        step = self._deploy_step or "准备中"
        self.set_status(
            f"正在一键部署… {self._deploy_elapsed()} | {step}"[:160])

    def _deploy_tick(self) -> None:
        self._deploy_tick_id = None
        if not self._deploy_running:
            return
        self.deploy_elapsed_text.set(self._deploy_elapsed())
        self._refresh_deploy_status_corner()
        self._deploy_tick_id = self.after(500, self._deploy_tick)

    def _set_deploy_controls_enabled(self, enabled: bool) -> None:
        state = "normal" if enabled else "disabled"
        for btn in getattr(self, "cloud_preset_buttons", []):
            btn.configure(state=state)
        if self.cloud_deploy_button is not None:
            self.cloud_deploy_button.configure(state=state)

    def _deploy_progress_start(self) -> None:
        self._deploy_running = True
        self._deploy_started_at = time.monotonic()
        self._deploy_step = "连接 SSH 并准备部署"
        self.deploy_status_text.set("正在一键部署… 连接 SSH 并准备部署")
        self.deploy_elapsed_text.set(self._deploy_elapsed())
        if self.deploy_log is not None:
            self.deploy_log.configure(state="normal")
            self.deploy_log.delete("1.0", "end")
            self.deploy_log.insert(
                "end", f"{time.strftime('%H:%M:%S')} 开始一键部署\n")
            self.deploy_log.see("end")
            self.deploy_log.configure(state="disabled")
        if self.deploy_progress_bar is not None:
            self.deploy_progress_bar.configure(mode="indeterminate"); self.deploy_progress_bar.start()
        self._set_deploy_controls_enabled(False)
        self._refresh_deploy_status_corner()
        if self._deploy_tick_id is None:
            self._deploy_tick_id = self.after(500, self._deploy_tick)

    def _deploy_progress_step(self, text: str) -> None:
        """Update panel step without ending the deployment."""
        self._deploy_step = text
        self.deploy_status_text.set(f"正在一键部署… {text}")
        self._append_cloud_log(text)

    def _deploy_progress_finish(self, ok: bool, text: str) -> None:
        elapsed = self._deploy_elapsed()
        self._deploy_running = False
        self._deploy_step = text
        if self._deploy_tick_id is not None:
            try:
                self.after_cancel(self._deploy_tick_id)
            except tk.TclError:
                pass
            self._deploy_tick_id = None
        if self.deploy_progress_bar is not None:
            self.deploy_progress_bar.stop(); self.deploy_progress_bar.configure(mode="determinate"); self.deploy_progress_bar.set(1 if ok else 0)
        mark = "✅ 部署成功" if ok else "❌ 部署失败"
        self.deploy_status_text.set(f"{mark}: {text}")
        self.deploy_elapsed_text.set(
            f"{elapsed} (总耗时)" if elapsed else "")
        if self.deploy_log is not None:
            self.deploy_log.configure(state="normal")
            self.deploy_log.insert(
                "end", f"{time.strftime('%H:%M:%S')} {mark}: {text}\n")
            self.deploy_log.see("end")
            self.deploy_log.configure(state="disabled")
        self._set_deploy_controls_enabled(True)
        self.set_status(f"{mark}: {text}"[:160])

    def _browse_key(self) -> None:
        path = filedialog.askopenfilename(title="选择 SSH 私钥文件")
        if path:
            self.cloud_key_path.set(path)

    def recognize_ssh_command(self) -> None:
        try:
            parsed = parse_ssh_command(self.ssh_command.get())
        except ValueError as exc:
            messagebox.showerror("识别登录指令失败", str(exc))
            return
        self._apply_parsed_ssh(parsed)
        self.set_status(
            f"已识别: {self.cloud_user.get()}@{parsed['host']}:{self.cloud_port.get()}")
        self.cloud_log_line(f"识别登录指令: {parsed}")

    def _cloud_kwargs(self) -> dict:
        # 主机为空但填了登录指令时自动识别, 所有云端动作共用此入口。
        self._autofill_ssh_from_command()
        try:
            port = int(self.cloud_port.get() or 22)
        except ValueError:
            raise cloud_mod.CloudError(f"SSH 端口不合法: {self.cloud_port.get()!r}")
        return {
            "host": self.cloud_host.get().strip(),
            "port": port,
            "user": self.cloud_user.get().strip() or "root",
            "password": self.cloud_password.get(),
            "key_path": self.cloud_key_path.get().strip(),
            "confirm_host_key": self._confirm_host_key,
        }

    def cloud_test(self) -> None:
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        self.run_async("SSH 测试连接", lambda: cloud_mod.test_ssh(**kwargs),
                       on_done=lambda msg: (self.cloud_log_line(msg),
                                            self.set_status(msg)))

    def cloud_detect_gpu(self) -> None:
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return

        def done(result):
            name = result.get("gpu_name") or "(未检测到)"
            recommended = result.get("recommended_gpu_type", "")
            if recommended:
                self.gpu_type.set(recommended)
            self.cloud_log_line(
                f"显卡检测: {name}, 推荐包类型: {recommended} (已自动选中, "
                "可手动改选)")
            self.set_status(f"显卡: {name} -> {recommended}")

        self.run_async("检测显卡", lambda: cloud_mod.detect_gpu_remote(**kwargs),
                       on_done=done)

    def cloud_probe_dir(self) -> None:
        """测试连接并探测目录 (自定义配置): fill remote work directory."""
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return

        def done(result):
            self.cloud_install_dir.set(result["install_dir"])
            self.cloud_log_line(result["message"] + " (可手动修改)")
            self.set_status(result["message"])

        def failed(exc):
            self.cloud_log_line(f"探测目录失败: {exc}")
            messagebox.showwarning(
                "探测目录失败",
                f"{exc}\n\n请手动填写「远程工作目录」后继续。")

        self.run_async(
            "测试连接并探测目录",
            lambda: cloud_mod.probe_remote_work_dir(**kwargs),
            on_done=done, on_error=failed)

    def cloud_deploy(self) -> None:
        if self._deploy_running:
            self.set_status("正在一键部署, 请等待部署完成")
            return
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        install_dir = self.cloud_install_dir.get().strip()
        if not install_dir:
            messagebox.showwarning(
                "缺少远程工作目录",
                "请先填写「远程工作目录」: 选 AutoDL/优云智算预设会自动预填, "
                "自定义配置可点「测试连接并探测目录」自动探测, 也可手动填写。")
            return
        gpu_type = normalize_gpu_type(self.gpu_type.get())
        package_url = cloud_mod.migrate_package_url(
            self.cloud_package_url.get(), gpu_type)
        env_pack_url = self.cloud_env_pack_url.get().strip()
        try:
            cloud_mod.env_pack_from_url(env_pack_url)
        except cloud_mod.CloudError as exc:
            messagebox.showwarning("环境包链接配置有误", str(exc))
            return

        def work():
            return cloud_mod.deploy_and_start(
                install_dir=install_dir, gpu_type=gpu_type,
                package_url=package_url, env_pack_url=env_pack_url,
                log=self.cloud_log_line, **kwargs)

        def done(result):
            # Token + port auto-fill the 变声 page; host stays 127.0.0.1
            # because the raw-TCP service is reached via the SSH tunnel
            # (AutoDL 6006/6008 mappings are HTTP-only).
            self.server_token.set(result["token"])
            self.server_host.set("127.0.0.1")
            self.server_port.set(str(result.get("port") or "8765"))
            self.cloud_log_line(f"部署完成, 状态: {result['status']}")
            if result.get("gpu_name"):
                self.cloud_log_line(
                    f"显卡: {result['gpu_name']} (部署包类型: "
                    f"{result.get('gpu_type')}, {result.get('package_file')})")
            if result.get("rvc_root"):
                self.cloud_log_line(f"RVC 根目录: {result['rvc_root']}")
            if result.get("deps_status"):
                self.cloud_log_line(f"依赖状态: {result['deps_status']}")
            self._deploy_progress_step(
                "云端服务已启动, 令牌与端口已填入变声页, "
                "正在自动建立 SSH 隧道…")
            if self.client is not None:
                # Service restarted with a fresh token; drop the stale
                # connection so the next action reconnects cleanly.
                self.client.disconnect()
                self.client = None

            deps_ok = result.get("deps_ok", True)
            deps_warning = (
                "" if deps_ok else
                f"\n\n警告: RVC 依赖未就绪, 引擎将直通假变声。\n"
                f"{result.get('deps_status', '')}\n"
                "请点云端页「环境修复」或重新一键部署, "
                "修好前不要开始变声。")
            if not deps_ok:
                self._deploy_progress_step(
                    "警告: 部署完成但 RVC 依赖未就绪, 当前只能直通假变声, "
                    "正在自动建立 SSH 隧道…")

            def tunnel_ready():
                self._deploy_progress_finish(
                    True,
                    "云端服务已部署并启动, SSH 隧道已自动建立"
                    + ("" if deps_ok else " (警告: RVC 依赖未就绪)"))
                if deps_ok:
                    messagebox.showinfo(
                        "部署完成",
                        "云端服务已部署并启动, SSH 隧道已自动建立, "
                        "令牌与端口已填入变声页。\n"
                        "回变声页上传模型 / 测试连接 / 开始变声即可。")
                else:
                    messagebox.showwarning(
                        "部署完成, 但 RVC 依赖未就绪",
                        "云端服务已启动, SSH 隧道已自动建立, "
                        "令牌与端口已填入变声页。" + deps_warning)

            def tunnel_failed(exc):
                self._deploy_progress_finish(
                    True, f"云端已部署并启动, 但 SSH 隧道建立失败: {exc}")
                messagebox.showwarning(
                    "部署成功, 隧道建立失败",
                    "云端服务已部署并启动, 令牌与端口已填入变声页, "
                    f"但 SSH 隧道建立失败:\n{exc}\n\n"
                    "请检查云端页 SSH 信息后, 点变声页「一键建立隧道」"
                    "或云端页「建立隧道」重试。" + deps_warning)

            if not self.cloud_host.get().strip() \
                    and not self.ssh_command.get().strip():
                # SSH info was cleared mid-deploy: _start_tunnel_async
                # would fire neither callback and strand the panel.
                tunnel_failed(cloud_mod.CloudError(
                    "SSH 地址为空, 无法自动建立隧道"))
            else:
                self._start_tunnel_async(on_ready=tunnel_ready,
                                         on_failed=tunnel_failed)

        def failed(exc):
            self._deploy_progress_finish(False, str(exc))
            messagebox.showerror(
                "一键部署失败",
                f"部署失败:\\n{exc}\\n\\n"
                "云端页「一键部署进度」面板保留了完整日志, "
                "可据此排查后重试。")

        self._deploy_progress_start()
        self.run_async("一键部署并启动云端", work, on_done=done,
                       on_error=failed)

    def cloud_service(self, action: str) -> None:
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        install_dir = self.cloud_install_dir.get()
        labels = {"start": "启动服务", "stop": "停止服务",
                  "restart": "重启服务", "status": "刷新状态"}
        self.run_async(
            labels[action],
            lambda: cloud_mod.service_action(action, install_dir=install_dir, **kwargs),
            on_done=lambda msg: (self.cloud_log_line(msg), self.set_status(msg)))

    def cloud_repair(self) -> None:
        if not messagebox.askyesno(
                "环境修复", "将删除云端 venv 并重新安装依赖, 然后重启服务。继续?"):
            return
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        install_dir = self.cloud_install_dir.get()

        def done(msg):
            self.cloud_log_line(msg)
            if "依赖验证失败" in msg or "未完全成功" in msg:
                self.set_status("警告: 环境修复后依赖仍未就绪, "
                                "引擎仍是直通假变声")
                messagebox.showwarning("环境修复未完全成功", msg)
            else:
                self.set_status("环境修复完成")
                messagebox.showinfo("环境修复完成", msg)

        self.run_async(
            "环境修复",
            lambda: cloud_mod.repair_environment(
                install_dir=install_dir,
                env_pack_url=self.cloud_env_pack_url.get().strip(),
                log=self.cloud_log_line, **kwargs),
            on_done=done)

    def cloud_download_log(self) -> None:
        path = filedialog.asksaveasfilename(
            title="保存云端日志", defaultextension=".log",
            initialfile="rvclink-server.log")
        if not path:
            return
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        install_dir = self.cloud_install_dir.get()
        self.run_async(
            "下载日志",
            lambda: cloud_mod.download_log(path, install_dir=install_dir, **kwargs),
            on_done=lambda saved: self.set_status(f"日志已保存到 {saved}"))

    def cloud_toggle_tunnel(self) -> None:
        """Shared by 云端页「建立隧道」and 变声页「一键建立隧道」."""
        if self._tunnel_active():
            self.tunnel.stop()
            self.tunnel = None
            self._sync_tunnel_ui()
            self.set_status("隧道已断开")
            return
        self._start_tunnel_async()

    def cloud_delete(self) -> None:
        install_dir = self.cloud_install_dir.get()
        if not messagebox.askyesno(
                "删除部署",
                f"将停止云端服务并删除整个安装目录:\n{install_dir}\n\n"
                "其中的云端模型也会一并删除且不可恢复。确定继续?"):
            return
        kwargs = self._require_ssh_info()
        if kwargs is None:
            return
        self.run_async(
            "删除部署",
            lambda: cloud_mod.delete_deployment(install_dir=install_dir, **kwargs),
            on_done=lambda msg: (self.cloud_log_line(msg), self.set_status(msg)))

    def cloud_balance(self) -> None:
        token = self.autodl_token.get()
        endpoint = self.autodl_endpoint.get().strip()

        def work():
            return cloud_mod.autodl_balance(token, endpoint)

        self.run_async("查询 AutoDL 余额", work,
                       on_done=lambda msg: self.autodl_result.set(msg))

    # ---------------------------------------------------------------- misc
    def on_close(self) -> None:
        try:
            save_config(self._gather_config())
        except (OSError, ValueError):
            pass
        self._stop_audio()
        if self.client is not None:
            self.client.disconnect()
        if self.tunnel is not None:
            self.tunnel.stop()
        self.destroy()


def smoke_test() -> int:
    """Build the UI, visit every page/tab, destroy, exit 0 (xvfb-friendly)."""
    app = RVCLinkApp()
    app.update_idletasks()
    app.update()
    for page in ("voice", "params", "cloud"):
        app.show_page(page)
        app.update_idletasks()
        app.update()
        assert app.current_page == page
    for tab in range(len(app.param_notebook.tabs())):
        app.param_notebook.select(tab)
        app.update_idletasks()
        app.update()
    # Exercise preset application and config round-trip in-memory.
    app.apply_preset_ui("低延迟")
    app.apply_preset_ui("自动调优")
    assert normalize_gpu_type(app.gpu_type.get()) in GPU_TYPES
    app.gpu_type.set("50 系")
    app.update_idletasks()
    assert "50x0" in app.gpu_package_info.get()
    app.gpu_type.set("普通 Nvidia")
    app.update_idletasks()
    assert app._gather_config()["gpu_type"] == "普通 Nvidia"
    # Provider presets: fixed order; switching presets preserves
    # user-entered SSH info (build-21 cleared it), work dir follows
    # the preset default only while still a default, and a manually
    # edited package URL wins over GPU/preset prefill.
    assert cloud_mod.CLOUD_PRESETS == ["AutoDL", "优云智算", "自定义配置"]
    app.cloud_host.set("connect.example.com")
    app.cloud_port.set("16190")
    app.cloud_user.set("alice")
    app.cloud_password.set("session-secret")
    app.cloud_key_path.set("/tmp/id_ed25519")
    app.ssh_command.set("ssh -p 16190 alice@connect.example.com")
    app.cloud_install_dir.set("/root/autodl-tmp/rvc-cloud")
    app.cloud_env_pack_url.set(cloud_mod.ENV_PACK_URL_NORMAL)
    app._env_pack_url_edited = False
    app._last_cloud_preset = "AutoDL"
    app.cloud_preset.set("AutoDL")
    app._apply_cloud_preset("优云智算")
    assert app.cloud_install_dir.get() == "/root/rvc-cloud"
    assert app.cloud_package_url.get().endswith("RVC20260718NvidiaEA.7z")
    assert app.cloud_env_pack_url.get() == cloud_mod.ENV_PACK_URL_NORMAL
    assert app.cloud_host.get() == "connect.example.com"
    assert app.cloud_port.get() == "16190"
    assert app.cloud_user.get() == "alice"
    assert app.cloud_password.get() == "session-secret"
    app.cloud_package_url.set("https://example.com/custom.zip")
    app.gpu_type.set("50 系")
    app.update_idletasks()
    assert app.cloud_package_url.get() == "https://example.com/custom.zip"
    # 50-series has no env pack yet: unedited field follows to empty.
    assert app.cloud_env_pack_url.get() == ""
    app.cloud_env_pack_url.set("https://example.com/my-env.tar.gz")
    app._apply_cloud_preset("自定义配置")
    # Custom preserves entered SSH info and the edited URL; the work
    # dir still held the 优云智算 default, so it follows custom ("").
    assert app.cloud_host.get() == "connect.example.com"
    assert app.cloud_password.get() == "session-secret"
    assert app.cloud_key_path.get() == "/tmp/id_ed25519"
    assert app.ssh_command.get().startswith("ssh -p 16190")
    assert app.cloud_install_dir.get() == ""
    assert app.cloud_package_url.get() == "https://example.com/custom.zip"
    assert app.cloud_env_pack_url.get() == \
        "https://example.com/my-env.tar.gz"  # manual env edit kept
    app.cloud_install_dir.set("/data/my-rvc")
    app._apply_cloud_preset("AutoDL")
    assert app.cloud_install_dir.get() == "/data/my-rvc"  # manual edit kept
    assert app.cloud_host.get() == "connect.example.com"
    assert app._gather_config()["cloud_preset"] == "AutoDL"
    assert app._gather_config()["cloud_env_pack_url"] == \
        "https://example.com/my-env.tar.gz"
    # Package/env-pack links are internal: no visible fields.
    app.show_page("cloud")
    app.update_idletasks()
    def _label_texts(widget):
        texts = []
        for child in widget.winfo_children():
            try:
                texts.append(str(child.cget("text")))
            except Exception:
                pass
            texts.extend(_label_texts(child))
        return texts
    _labels = _label_texts(app)
    assert "RVC 包下载链接" not in _labels
    assert "环境包下载链接" not in _labels
    # 咬字 section on the voice page + persisted switch in CONFIG.
    assert "启用咬字算法" in _labels
    assert "录制干声" in _labels
    app.articulation_enabled.set(True)
    assert app.current_server_config()["articulation_enabled"] is True
    assert app._gather_config()["articulation_enabled"] is True
    app.articulation_enabled.set(False)
    assert app.current_server_config()["articulation_enabled"] is False
    # Deploy progress panel: visible state, controls disabled while
    # running, preset switch blocked, state survives page switches.
    app.show_page("cloud")
    app._deploy_progress_start()
    assert app._deploy_running
    assert "正在一键部署" in app.deploy_status_text.get()
    assert "正在一键部署" in app.status_text.get()
    assert all(str(b.cget("state")) == "disabled"
               for b in app.cloud_preset_buttons)
    assert str(app.cloud_deploy_button.cget("state")) == "disabled"
    app._apply_cloud_preset("优云智算")
    assert app.cloud_preset.get() == "AutoDL"
    app._append_cloud_log("在服务器上下载魔塔包 RVC20260718NvidiaEA.7z …")
    assert "下载魔塔包" in app.deploy_status_text.get()
    assert "下载魔塔包" in app.deploy_log.get("1.0", "end")
    app.show_page("voice")
    app.update_idletasks()
    app.show_page("cloud")
    app.update_idletasks()
    assert app._deploy_running
    assert "下载魔塔包" in app.deploy_status_text.get()
    app._deploy_progress_finish(True, "云端服务已部署并启动")
    assert not app._deploy_running
    assert "部署成功" in app.deploy_status_text.get()
    assert all(str(b.cget("state")) == "normal"
               for b in app.cloud_preset_buttons)
    assert str(app.cloud_deploy_button.cget("state")) == "normal"
    params = app.current_params()
    assert params["f0_method"] in F0_METHODS
    app.destroy()
    print("SMOKE OK: UI built, 3 pages + 3 param tabs switched, presets applied")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description="RVCLink client (clean-room rebuild)")
    parser.add_argument("--smoke-test", action="store_true",
                        help="build UI, switch all pages, exit 0 (for xvfb-run)")
    args = parser.parse_args(argv)
    if args.smoke_test:
        return smoke_test()
    app = RVCLinkApp()
    app.mainloop()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

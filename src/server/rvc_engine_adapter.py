"""Adapter for a downloaded RVC package (ModelScope .7z deployment).

When the one-click deploy downloads an RVC package onto the cloud
host, it records the located package root in ``rvc_env.sh`` as
``RVC_PACKAGE_ROOT``.  This adapter loads that package's real-time
voice-conversion pipeline and uses it for streaming inference.

Verified package layout (live, 2026-12-14, RTX 4090D / AutoDL):
``RVC20260723Nvidia.7z`` extracts to ``RVC20260718Nvidia/`` with
``infer/rtrvc.py`` exposing ``RVC(key, formant, pth_path, index_path,
index_rate, config, last_rvc=None)`` and
``infer(input_wav_16k_tensor, block_frame_16k, skip_head,
return_length, f0method) -> tensor at model sample rate``.
Bundled assets: ``assets/hubert_base`` (Transformers), ``assets/rmvpe``,
``assets/weights/*.pth`` + ``assets/indices/*.index`` voice models.
The package ``Config`` class parses ``sys.argv``, so this adapter
passes a minimal namespace (``device`` / ``is_half`` — the only fields
``infer.rtrvc.RVC`` reads) instead of constructing it.  RMVPE weights
are loaded via the relative path ``assets/rmvpe/rmvpe.pt``, so the
adapter chdirs into the package root before constructing/inferring.

Honesty boundary: ``mode="rvc"`` is reported only when the pipeline
constructed successfully (``net_g`` present — the package constructor
swallows its own exceptions) *and* a model was accepted;
``inference_verified`` flips true only after a real chunk returns
finite audio.  Any failure falls back to :class:`PassthroughEngine`
with the precise reason in :meth:`RVCPackageEngine.status`, which the
server includes in READY / STATS / MODEL_STATE.  The
``config["articulation_enabled"]`` enables the 咬字 pad (see
ArticulationPad semantics below); ``config["extensions"]`` is still
forwarded untouched.
"""

from __future__ import annotations

import importlib
import logging
import os
import sys
import threading
import time
import traceback
from pathlib import Path
from types import SimpleNamespace
from typing import Optional, Tuple

import numpy as np

try:
    import soxr  # high-quality resampler (ships with librosa deps)
except ImportError:  # pragma: no cover - depends on cloud image
    soxr = None  # type: ignore[assignment]

try:
    from server.engine import PassthroughEngine, resolve_output_rate
except ImportError:  # running inside the server package directory
    from engine import PassthroughEngine, resolve_output_rate  # type: ignore[no-redef]

log = logging.getLogger("rvc_server.rvc_adapter")

PACKAGE_ROOT_ENV_VAR = "RVC_PACKAGE_ROOT"

_ROOT_MARKERS = ("infer-web.py", "webui.py", "configs", "assets", "tools")

# (module, class) candidates for a streaming/real-time RVC pipeline,
# in preference order.  ``infer.rtrvc`` is the verified ModelScope
# package layout; the rest cover other RVC forks.
_STREAMING_CANDIDATES = (
    ("infer.rtrvc", "RVC"),
    ("infer.lib.rtrvc", "RVC"),
    ("tools.rvc_for_realtime", "RVC"),
    ("lib.rtrvc", "RVC"),
    ("rtrvc", "RVC"),
)
_FILE_PIPELINE_CANDIDATES = (
    ("infer.modules.vc.modules", "VC"),
    ("infer.vc.modules", "VC"),
)


def _resample_linear(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    if src_sr == dst_sr or samples.size == 0:
        return samples.astype(np.float32, copy=False)
    n_out = max(1, int(round(samples.size * dst_sr / src_sr)))
    x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def _resample(samples: np.ndarray, src_sr: int, dst_sr: int) -> np.ndarray:
    """Resample mono float audio (soxr if available, else linear).

    Linear interpolation audibly dulls/aliases speech (48 kHz mic ->
    16 kHz HuBERT input and model rate -> 48 kHz output); soxr is a
    proper polyphase resampler and ships with the librosa dependency
    set installed on the cloud host.
    """
    if src_sr == dst_sr or samples.size == 0:
        return samples.astype(np.float32, copy=False)
    if soxr is not None:
        try:
            out = soxr.resample(
                np.ascontiguousarray(samples, dtype=np.float32),
                int(src_sr), int(dst_sr))
            return np.asarray(out, dtype=np.float32).reshape(-1)
        except Exception:  # noqa: BLE001 - never break the stream
            log.exception("soxr resample failed; linear fallback")
    return _resample_linear(samples, src_sr, dst_sr)


# ---------------------------------------------------------------------------
# SOLA crossfade (pure helpers, unit-tested)
# ---------------------------------------------------------------------------
# Correct SOLA semantics (mirroring the package's realtime_gui):
# emission is delayed by crossfade+search frames of *future* input.
# The input window is context + block + crossfade + search frames
# and advances exactly one block per chunk; the pipeline returns
# block+crossfade+search frames whose timeline starts contiguous
# with the previous emitted block's end.  The previous return's
# segment *beyond* its emitted block (the SOLA buffer) shares its
# timeline with the new return's head, so correlation search finds
# the offset where they best match and the head is crossfaded from
# buffer to new audio.  Without this, every block boundary is a
# phase discontinuity — the "electric mic / network stutter"
# artefact heard on real devices.  (An earlier version instead
# re-requested head overlap from the past context and crossfaded
# against the previous emitted tail, repeating crossfade-length
# timeline every block — audible stutter; do not reintroduce.)

def sola_params(config: dict, sample_rate: int,
                block_len: int) -> Tuple[int, int, int, int]:
    """(crossfade_samples, search_samples, crossfade_frames, search_frames).

    ``crossfade`` config is seconds (default 0.05, clamped 0-0.1);
    ``sola_search_window`` is ms (default 20, clamped 0-50).  Frames
    are the pipeline's 10 ms units.  Both are capped at half the
    block so very short blocks still emit exactly one block.
    """
    try:
        cf_sec = float(config.get("crossfade", 0.05))
    except (TypeError, ValueError):
        cf_sec = 0.05
    try:
        search_ms = float(config.get("sola_search_window", 20.0))
    except (TypeError, ValueError):
        search_ms = 20.0
    cf_frames = int(round(max(0.0, min(0.1, cf_sec)) * 100))
    search_frames = int(round(max(0.0, min(50.0, search_ms)) / 10.0))
    cap = max(0, block_len // 2)
    cf = min(int(round(cf_frames * sample_rate / 100.0)), cap)
    search = min(int(round(search_frames * sample_rate / 100.0)), cap)
    if cf <= 0:
        return 0, 0, 0, 0
    return cf, search, cf_frames, search_frames


def sola_crossfade(prev_buffer: Optional[np.ndarray],
                   extended: np.ndarray,
                   block_len: int, crossfade_len: int,
                   search_len: int) -> Tuple[np.ndarray, np.ndarray]:
    """Crossfade one extended block against the previous SOLA buffer.

    ``extended`` holds ``block_len + crossfade_len + search_len``
    samples starting contiguous with the previous emitted block's
    end; ``prev_buffer`` is the previous extended segment's
    ``crossfade_len`` samples *beyond* its emitted block, i.e. the
    same timeline as this head.  Returns ``(block, new_buffer)``
    with ``block`` exactly ``block_len`` samples (head crossfaded
    from ``prev_buffer`` to the correlation-aligned new audio) and
    ``new_buffer`` the ``crossfade_len`` samples beyond the emitted
    block, for the next call.  With no previous buffer (first block
    / after a reset) the nominal mid-search offset is emitted
    unblended.  Short ``extended`` input (pipeline returned fewer
    frames than requested) degrades the search window, zero-pads
    the emitted block and/or the new buffer.
    """
    extended = np.asarray(extended, dtype=np.float32).reshape(-1)
    cf = max(0, min(int(crossfade_len), block_len))
    if cf == 0:
        out = np.zeros(block_len, dtype=np.float32)
        n = min(block_len, extended.size)
        out[:n] = extended[:n]
        return out, out[:0]
    # Search room actually available beyond block+buffer.
    search = max(0, min(int(search_len),
                        extended.size - block_len - cf))
    blend = prev_buffer is not None and len(prev_buffer) >= cf
    if not blend:
        offset = search // 2
    else:
        buffer = np.asarray(prev_buffer, dtype=np.float32).reshape(-1)[:cf]
        # Correlation search: offset whose head best matches buffer.
        # Normalise by segment energy so loud segments don't always win.
        offset, best_score = 0, -np.inf
        buffer_energy = float(np.dot(buffer, buffer))
        for candidate in range(search + 1):
            segment = extended[candidate:candidate + cf]
            if segment.size < cf:  # short extended: pad for scoring
                segment = np.pad(segment, (0, cf - segment.size))
            denom = np.sqrt(float(np.dot(segment, segment))
                            * buffer_energy)
            score = (float(np.dot(segment, buffer)) / denom
                     if denom > 1e-12 else 0.0)
            if score > best_score:
                offset, best_score = candidate, score
    out = np.zeros(block_len, dtype=np.float32)
    head = extended[offset:offset + block_len]
    out[:head.size] = head
    if blend:
        fade = np.linspace(0.0, 1.0, cf, endpoint=False,
                           dtype=np.float32)
        out[:cf] = out[:cf] * fade + buffer * (1.0 - fade)
    new_buffer = np.zeros(cf, dtype=np.float32)
    future = extended[offset + block_len:offset + block_len + cf]
    new_buffer[:future.size] = future
    return out, new_buffer



# ---------------------------------------------------------------------------
# Noise gate (pure helper, unit-tested)
# ---------------------------------------------------------------------------
# RVC synthesises audible background noise from digital silence (real-
# device report 2026-12-15: mic muted, output still hissed).  The
# passthrough engine gates on response_threshold but the adapter
# ignored it.  Inference still runs every block (rolling-buffer /
# SOLA continuity); only the emitted block is multiplied by a smooth
# gain envelope: fast attack, ~250 ms hangover so quiet speech tails
# are not chopped, ~80 ms release fade so closing makes no click.

def input_rms_db(pcm: bytes) -> float:
    """RMS level of mono int16 PCM in dBFS (-120 for silence)."""
    samples = np.frombuffer(pcm[:len(pcm) - len(pcm) % 2],
                            dtype="<i2").astype(np.float64) / 32768.0
    if samples.size == 0:
        return -120.0
    rms = float(np.sqrt(np.mean(np.square(samples))))
    return 20.0 * np.log10(rms) if rms > 1e-9 else -120.0


class NoiseGate:
    """Smooth per-block gain envelope driven by input level."""

    def __init__(self, attack_ms: float = 8.0, hangover_ms: float = 250.0,
                 release_ms: float = 80.0) -> None:
        self.attack_ms = attack_ms
        self.hangover_ms = hangover_ms
        self.release_ms = release_ms
        self.gain = 0.0
        self._hangover_left_ms = 0.0

    def reset(self) -> None:
        self.gain = 0.0
        self._hangover_left_ms = 0.0

    def envelope(self, level_db: float, threshold_db: float,
                 block_len: int, sample_rate: int) -> np.ndarray:
        """Gain envelope for one block; advances gate state."""
        if block_len <= 0 or sample_rate <= 0:
            return np.zeros(max(0, block_len), dtype=np.float32)
        block_ms = block_len / sample_rate * 1000.0
        if level_db >= threshold_db:
            target = 1.0
            self._hangover_left_ms = self.hangover_ms
        elif self._hangover_left_ms > 0.0:
            target = 1.0
            self._hangover_left_ms = max(
                0.0, self._hangover_left_ms - block_ms)
        else:
            target = 0.0
        ramp_ms = self.attack_ms if target > self.gain else self.release_ms
        step = 1.0 / max(1.0, ramp_ms / 1000.0 * sample_rate)
        steps = step * np.arange(1, block_len + 1, dtype=np.float64)
        if target > self.gain:
            env = np.minimum(target, self.gain + steps)
        else:
            env = np.maximum(target, self.gain - steps)
        self.gain = float(env[-1])
        return env.astype(np.float32)

    def apply(self, out: np.ndarray, level_db: float,
              threshold_db: float, sample_rate: int) -> np.ndarray:
        env = self.envelope(level_db, threshold_db, out.size, sample_rate)
        return (out * env).astype(np.float32)


# ---------------------------------------------------------------------------
# De-esser (pure helper, unit-tested)
# ---------------------------------------------------------------------------
# Real-device recording 2026-12-16: occasional harsh "滋" bursts on
# sibilants (滋/切) — >8 kHz energy 7-10% of total vs 0.1-0.3%
# normally, no clicks in silence.  RVC output exaggerates sibilant
# HF; a gentle dynamic de-esser tames only HF bursts: split off the
# ~6 kHz+ component (moving-average lowpass complement), follow its
# envelope relative to broadband, and pull the HF component down by
# up to ~6 dB when the ratio exceeds what normal speech produces.
# Pure numpy FIR (moving averages with carried tails) — vectorised,
# trivial CPU, no scipy dependency in the audio path.

class DeEsser:
    """Stateful per-stream HF-burst attenuator."""

    def __init__(self, cutoff_hz: float = 6000.0,
                 ratio_threshold: float = 0.30,
                 max_reduction_db: float = 6.0,
                 env_ms: float = 5.0, smooth_ms: float = 8.0,
                 floor: float = 0.002) -> None:
        self.cutoff_hz = cutoff_hz
        self.ratio_threshold = ratio_threshold
        self.min_gain = 10.0 ** (-max_reduction_db / 20.0)
        self.env_ms = env_ms
        self.smooth_ms = smooth_ms
        self.floor = floor
        self.last_gain = 1.0
        self._rate = 0
        self._tails: dict = {}

    def reset(self) -> None:
        self.last_gain = 1.0
        self._rate = 0
        self._tails = {}

    def _moving_average(self, x: np.ndarray, length: int,
                        key: str) -> np.ndarray:
        """Causal moving average carrying state across blocks."""
        if length <= 1:
            return x.astype(np.float64, copy=False)
        tail = self._tails.get(key)
        if tail is None or tail.size != length - 1:
            tail = np.zeros(length - 1, dtype=np.float64)
        joined = np.concatenate([tail, x.astype(np.float64)])
        csum = np.concatenate([[0.0], np.cumsum(joined)])
        out = (csum[length:] - csum[:-length]) / length
        self._tails[key] = joined[-(length - 1):] if length > 1 else tail
        return out

    def process(self, out: np.ndarray, sample_rate: int) -> np.ndarray:
        x = np.asarray(out, dtype=np.float64).reshape(-1)
        if x.size == 0 or sample_rate <= 0:
            return out
        if sample_rate != self._rate:
            self.reset()
            self._rate = int(sample_rate)
        # Below ~12 kHz there is no 6 kHz+ band worth taming.
        if sample_rate < 16000:
            self.last_gain = 1.0
            return out
        low_len = max(2, int(round(sample_rate / self.cutoff_hz)))
        # Two cascaded moving averages: a single MA leaks too much
        # 8 kHz into the "low" part for the gain to bite.
        low = self._moving_average(
            self._moving_average(x, low_len, "low1"), low_len, "low2")
        hf = x - low
        env_len = max(1, int(round(sample_rate * self.env_ms / 1000.0)))
        hf_env = self._moving_average(np.abs(hf), env_len, "hf_env")
        broad_env = self._moving_average(np.abs(x), env_len, "broad_env")
        ratio = hf_env / np.maximum(broad_env, 1e-9)
        gain = np.ones_like(x)
        active = (ratio > self.ratio_threshold) & (broad_env > self.floor)
        gain[active] = np.maximum(
            self.min_gain, self.ratio_threshold / ratio[active])
        smooth_len = max(1, int(round(
            sample_rate * self.smooth_ms / 1000.0)))
        gain = self._moving_average(gain, smooth_len, "gain")
        gain = np.clip(gain, self.min_gain, 1.0)
        self.last_gain = float(gain.min())
        return (x - hf * (1.0 - gain)).astype(np.float32)


# ---------------------------------------------------------------------------
# 咬字算法 (articulation pad), mirroring rvc_articulation/core.py
# ---------------------------------------------------------------------------
# Semantics of the package's ArticulationPad, at 16 kHz: the recorded
# dry voice fills the extra-context window (tile if short, keep the
# last extra_frame samples, normalise peak to 0.35); on the first
# frame the whole context is the pad (apply_initial), and every
# following frame pins the resident first half of the context to the
# pad (pin_resident) so the model always conditions on the user's
# dry voice.  Local GUI requires extra_time > 0; same here.
ARTICULATION_PAD_PEAK = 0.35
ARTICULATION_PAD_RELATIVE = ("rvc_articulation", "articulation_pad.wav")


def prepare_articulation_pad(wave16k: np.ndarray,
                             context_samples: int) -> np.ndarray:
    """Tile/trim + peak-normalise a 16 kHz pad to the context length.

    Pure helper (unit-tested).  Raises ValueError on empty context or
    a pad shorter than one 10 ms frame, mirroring core.load().
    """
    context_samples = int(context_samples)
    if context_samples <= 0:
        raise ValueError(
            "咬字算法需要非零的实时上下文: 请把额外推理时长调到 0 秒以上")
    wave = np.asarray(wave16k, dtype=np.float32).reshape(-1)
    if wave.size < 160:
        raise ValueError("咬字干声太短: 请录制约 5 秒的连续干声后重试")
    if wave.size < context_samples:
        wave = np.tile(
            wave, int(np.ceil(context_samples / wave.size)))
    wave = np.ascontiguousarray(wave[-context_samples:])
    peak = float(np.max(np.abs(wave))) if wave.size else 0.0
    if peak > 1e-6:
        wave = wave * (ARTICULATION_PAD_PEAK / peak)
    return wave.astype(np.float32)


def articulation_resident_samples(context_samples: int) -> int:
    """Resident (pinned) length: first half, 10 ms-frame aligned."""
    return (int(context_samples) // 2 // 160) * 160


def apply_articulation_pad(window: np.ndarray, pad: np.ndarray,
                           context_samples: int, *,
                           initial: bool) -> np.ndarray:
    """Pin pad into the context head of a 16 kHz input window.

    ``initial`` fills the whole context (first frame after reset);
    otherwise only the resident first half is pinned.  Returns a
    copy; the rolling buffer itself is never mutated by the pad.
    """
    out = np.array(window, dtype=np.float32, copy=True)
    context_samples = min(int(context_samples), out.size, pad.size)
    if context_samples <= 0:
        return out
    count = (context_samples if initial
             else articulation_resident_samples(context_samples))
    if count > 0:
        out[:count] = pad[:count]
    return out


def load_articulation_wave16k(path: Path) -> np.ndarray:
    """Load a pad wav as mono float32 at 16 kHz (soundfile/librosa)."""
    wave = None
    rate = 16000
    try:
        import soundfile as sf
        data, rate = sf.read(str(path), always_2d=False)
        wave = np.asarray(data, dtype=np.float32)
        if wave.ndim > 1:
            wave = wave.mean(axis=1)
    except Exception:  # noqa: BLE001 - try librosa next
        wave = None
    if wave is None:
        try:
            import librosa
            wave, rate = librosa.load(str(path), sr=16000, mono=True)
            wave = np.asarray(wave, dtype=np.float32).reshape(-1)
            rate = 16000
        except Exception:  # noqa: BLE001 - stdlib wav last resort
            import wave as wave_mod
            with wave_mod.open(str(path), "rb") as wav:
                rate = wav.getframerate()
                channels = wav.getnchannels()
                width = wav.getsampwidth()
                raw = wav.readframes(wav.getnframes())
            if width != 2:
                raise ValueError(f"不支持的干声采样位宽: {width * 8} bit")
            wave = (np.frombuffer(raw, dtype="<i2")
                    .astype(np.float32) / 32768.0)
            if channels > 1:
                wave = wave.reshape(-1, channels).mean(axis=1)
    return _resample(np.asarray(wave, dtype=np.float32).reshape(-1),
                     int(rate), 16000)


class RVCPackageEngine:
    """RVC-package-backed engine with passthrough fallback + status."""

    def __init__(self, package_root: Optional[str] = None) -> None:
        self.package_root = (
            package_root or os.environ.get(PACKAGE_ROOT_ENV_VAR, "")
        ).strip()
        self._fallback = PassthroughEngine()
        self._pipeline = None          # constructed RVC object, if any
        self._pipeline_cls = None      # imported RVC class, if any
        self._pipeline_kind = ""       # e.g. "infer.rtrvc.RVC"
        self._load_attempted = False
        self._mode = "passthrough"     # "rvc" only when truly ready
        self._reason = (
            "RVC 包尚未加载 (等待选择模型/首个音频块)"
            if self.package_root else
            f"未设置 {PACKAGE_ROOT_ENV_VAR}, 使用直通引擎"
        )
        self._torch_info = ""
        self._inference_verified = False
        self._lock = threading.Lock()
        self._buffer_16k = np.zeros(0, dtype=np.float32)
        self._sola_buffer: Optional[np.ndarray] = None
        self._sola_key: Optional[tuple] = None
        self._gate = NoiseGate()
        self._deesser = DeEsser()
        # 咬字 pad state; active only when a pad was really pinned
        # into the last inferred window (never faked in stats).
        self._articulation_enabled = False
        self._articulation_active = False
        self._articulation_reason = "咬字未启用"
        self._articulation_pad = None        # prepared 16 kHz pad
        self._articulation_pad_key = None    # (path, mtime, context)
        self._articulation_primed = False    # initial fill done
        self._articulation_logged_key = None
        self.model_path: Optional[str] = None
        self.index_path: Optional[str] = None
        self._model_loaded = False
        self._cuda_graph = False
        self._cuda_graph_prewarm = False
        self._precision = ""        # fp16 / fp32 / cpu, official rule
        self._precision_ok = True   # False: GPU present but unusable
        self._precision_mode = "auto"  # auto / fp16 / fp32 (client)

    # -- reporting ---------------------------------------------------------
    @property
    def name(self) -> str:
        if self._mode == "rvc":
            return f"rvc-package ({self.package_root})"
        return "passthrough (RVC 包未就绪, 见 engine_status.reason)"

    def status(self) -> dict:
        """Precise engine status for READY / STATS / MODEL_STATE."""
        return {
            "mode": self._mode,
            "package_root": self.package_root or None,
            "reason": self._reason,
            "torch": self._torch_info or None,
            "model": (os.path.basename(self.model_path)
                      if self.model_path else None),
            "model_loaded": self._model_loaded,
            "inference_verified": self._inference_verified,
            "pipeline": self._pipeline_kind or None,
            "tgt_sr": getattr(self._pipeline, "tgt_sr", None),
            "articulation_enabled": bool(
                getattr(self, "_articulation_enabled", False)),
            "articulation_active": bool(
                getattr(self, "_articulation_active", False)),
            "articulation_reason": getattr(
                self, "_articulation_reason", "咬字未启用"),
            "cuda_graph": bool(getattr(self, "_cuda_graph", False)),
            "cuda_graph_prewarm": bool(
                getattr(self, "_cuda_graph_prewarm", False)),
            "precision": getattr(self, "_precision", "") or None,
            "precision_mode": getattr(self, "_precision_mode", "auto"),
            "cuda_graph_stats": self._cuda_graph_stats(),
            "precision_ok": bool(getattr(self, "_precision_ok", True)),
            "articulation_pad_cloud": self._articulation_pad_cloud(),
        }

    def _cuda_graph_stats(self) -> dict:
        """Aggregate capture/replay/fallback counters from graph caches.

        A capture failure marks that shape failed and silently runs
        eager forever (tools/cuda_graph _GraphCache); counting
        fallbacks makes a mid-stream acceleration loss visible.
        """
        totals = {"captures": 0, "replays": 0, "fallbacks": 0,
                  "evictions": 0, "failed_shapes": 0}
        seen = set()
        stack = [getattr(self, "_pipeline", None)]
        depth = 0
        while stack and depth < 3:
            nxt = []
            for obj in stack:
                if obj is None or id(obj) in seen:
                    continue
                seen.add(id(obj))
                cache = getattr(obj, "_rvc_cuda_graph_cache", None)
                if cache is not None:
                    totals["captures"] += getattr(cache, "capture_count", 0)
                    totals["replays"] += getattr(cache, "replay_count", 0)
                    totals["fallbacks"] += getattr(
                        cache, "fallback_count", 0)
                    totals["evictions"] += getattr(
                        cache, "eviction_count", 0)
                    totals["failed_shapes"] += len(
                        getattr(cache, "failures", ()))
                for value in vars(obj).values() if hasattr(
                        obj, "__dict__") else ():
                    if hasattr(value, "__dict__"):
                        nxt.append(value)
            stack, depth = nxt, depth + 1
        return totals

    def _articulation_pad_cloud(self) -> bool:
        """True when a usable dry-voice pad exists on the server.

        The client label must reflect the cloud pad (what inference
        actually pins), not a local recording file.
        """
        if not self.package_root:
            return False
        pad = Path(self.package_root).joinpath(*ARTICULATION_PAD_RELATIVE)
        try:
            return pad.is_file() and pad.stat().st_size > 16000
        except OSError:
            return False

    # -- lazy loading --------------------------------------------------------
    def _validate_root(self) -> Optional[str]:
        if not self.package_root:
            return f"未设置 {PACKAGE_ROOT_ENV_VAR}"
        root = Path(self.package_root)
        if not root.is_dir():
            return f"RVC 包目录不存在: {self.package_root}"
        found = [m for m in _ROOT_MARKERS if (root / m).exists()]
        if not ({"infer-web.py", "webui.py"} & set(found)) and len(found) < 2:
            return (f"{self.package_root} 不像 RVC 根目录 "
                    f"(标记仅有 {found or '无'}, 需要 infer-web.py/webui.py "
                    "或 configs/assets/tools 中的至少两个)")
        return None

    def _probe_torch(self) -> None:
        try:
            import torch
            cuda = (torch.cuda.get_device_name(0)
                    if torch.cuda.is_available() else "CUDA 不可用")
            self._torch_info = f"torch {torch.__version__}, {cuda}"
        except Exception as exc:  # noqa: BLE001 - report, don't crash
            self._torch_info = f"torch 导入失败: {exc}"

    def _configure_cuda_graph(self) -> None:
        """Enable the package's CUDA Graph paths when supported.

        The EA package ships tools/cuda_graph and gates every graph
        call on env RVC_CUDA_GRAPH=1, which only configs/config.py
        sets (via configure_cuda_graph's probe).  The local GUI
        imports that module; this server never did, so cloud
        inference silently ran without graphs.  Live A/B on the
        2080 Ti instance 2026-12-17: wall p50 40.3 -> 13.5 ms per
        0.05 s block with graphs on.  Respect an explicit
        RVC_CUDA_GRAPH=0 from the operator; probe failure or an
        older package without the module leaves graphs off.
        """
        self._cuda_graph = False
        if os.environ.get("RVC_CUDA_GRAPH") == "0":
            log.info("CUDA Graph disabled by RVC_CUDA_GRAPH=0")
            return
        try:
            import torch
            if not torch.cuda.is_available():
                return
            module = importlib.import_module("tools.cuda_graph")
            enabled = bool(module.configure_cuda_graph(
                torch.device("cuda", torch.cuda.current_device())))
        except Exception as exc:  # noqa: BLE001 - graphs are optional
            log.warning("CUDA Graph configure failed, continuing "
                        "without graphs: %s", exc)
            return
        self._cuda_graph = enabled
        log.info("CUDA Graph %s", "enabled" if enabled
                 else "not supported on this device, disabled")

    def _ensure_loaded(self) -> None:
        """Import the pipeline class (construction needs a model)."""
        if self._load_attempted:
            return
        self._load_attempted = True
        error = self._validate_root()
        if error:
            self._reason = error + "; 使用直通引擎"
            log.warning(self._reason)
            return
        root = str(Path(self.package_root).resolve())
        if root not in sys.path:
            sys.path.insert(0, root)
        # Package code loads assets via relative paths (assets/rmvpe/…).
        try:
            os.chdir(root)
        except OSError as exc:
            log.warning("chdir to RVC root failed: %s", exc)
        self._probe_torch()
        self._configure_cuda_graph()
        failures = []
        for module_name, class_name in _STREAMING_CANDIDATES:
            try:
                module = importlib.import_module(module_name)
                cls = getattr(module, class_name)
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{module_name}.{class_name}: {exc}")
                continue
            self._pipeline_cls = cls
            self._pipeline_kind = f"{module_name}.{class_name}"
            self._reason = (f"已导入流式管线 {self._pipeline_kind}, "
                            "等待选择模型")
            log.info(self._reason)
            return
        for module_name, class_name in _FILE_PIPELINE_CANDIDATES:
            try:
                importlib.import_module(module_name)
                failures.append(
                    f"{module_name}.{class_name} 可导入, 但它是文件级管线, "
                    "没有流式分块推理接口")
            except Exception as exc:  # noqa: BLE001
                failures.append(f"{module_name}.{class_name}: {exc}")
        self._reason = (
            "未能加载 RVC 流式管线, 使用直通引擎。尝试结果: "
            + "; ".join(failures)
            + f"。{self._torch_info}。"
        )
        log.warning(self._reason)

    # -- engine contract -----------------------------------------------------
    def set_model(self, model_path: Optional[str],
                  index_path: Optional[str] = None) -> None:
        with self._lock:
            self._set_model_locked(model_path, index_path)

    def _set_model_locked(self, model_path, index_path) -> None:
        if True:
            self.model_path = model_path
            self.index_path = index_path
            self._model_loaded = False
            self._buffer_16k = np.zeros(0, dtype=np.float32)
            self._sola_buffer = None
            self._sola_key = None
            self._gate.reset()
            self._deesser.reset()
            self._articulation_primed = False
            self._articulation_active = False
            self._fallback.set_model(model_path, index_path)
            self._ensure_loaded()
            if self._pipeline_cls is None or not model_path:
                if model_path and self._mode != "rvc":
                    log.info("模型已记录但管线未就绪, 直通处理: %s", model_path)
                return
            try:
                pipeline = self._construct_pipeline(model_path, index_path)
            except Exception as exc:  # noqa: BLE001
                self._mode = "passthrough"
                self._reason = (f"RVC 管线构造/模型加载失败, 使用直通引擎: "
                                f"{exc}\n{traceback.format_exc(limit=3)}")
                log.warning(self._reason)
                return
            self._pipeline = pipeline
            self._model_loaded = True
            self._mode = "rvc"
            # Warm up now (RMVPE load + CUDA-graph capture took ~19 s
            # on first audio in live testing) so the first real chunk
            # is fast; failure here is reported, not fatal.
            try:
                # Prewarm the common preset framings so CUDA Graph
                # capture (~0.6 s per shape live) happens here, not
                # on the first spoken blocks; the local GUI does the
                # same via prewarm_cuda_graph at stream start.
                out = np.zeros(0, dtype=np.float32)
                for sample_sec, extra_sec in ((0.05, 0.5), (0.1, 0.8),
                                              (0.25, 1.0), (0.26, 1.4)):
                    dummy = np.zeros(
                        int(16000 * sample_sec), dtype="<i2").tobytes()
                    out = self._infer_chunk(
                        dummy,
                        {"extra_inference_time": extra_sec,
                         "crossfade": 0.05, "sola_search_window": 20.0,
                         "f0_method": "fcpe"},
                        16000, 32000)
                self._buffer_16k = np.zeros(0, dtype=np.float32)
                self._sola_buffer = None
                self._sola_key = None
                self._gate.reset()
                self._deesser.reset()
                self._articulation_primed = False
                self._articulation_active = False
                if out.size and np.all(np.isfinite(out)):
                    self._inference_verified = True
                    self._cuda_graph_prewarm = bool(self._cuda_graph)
            except Exception as exc:  # noqa: BLE001
                self._cuda_graph_prewarm = False
                log.warning("RVC warmup failed (will retry on audio): %s", exc)
            self._reason = (
                f"RVC 管线 {self._pipeline_kind} 已加载模型 "
                f"{os.path.basename(model_path)}"
                f" (tgt_sr={getattr(pipeline, 'tgt_sr', '?')}, "
                f"{self._torch_info})")
            log.info(self._reason)

    @staticmethod
    def _device_and_half():
        """Mirror the package's official GPU/precision rule.

        configs/config.py get_device_dtype_sm: below 4 GiB or SM 5.3
        the GPU is not selected (CPU fp32); Pascal SM 6.1 and GTX
        16-series use fp32; newer CUDA GPUs use fp16.  The server
        previously used is_half=bool(cuda), which would run fp16 on
        Pascal/16-series cards the official GUI keeps in fp32.
        """
        import re

        import torch
        if not torch.cuda.is_available():
            return "cpu", False
        try:
            major, minor = torch.cuda.get_device_capability(0)
            name = torch.cuda.get_device_name(0)
            mem_gb = (torch.cuda.get_device_properties(0).total_memory
                      / (1024 ** 3) + 0.4)
        except Exception:  # noqa: BLE001 - fall back to plain CUDA
            return "cuda:0", True
        sm = major + minor / 10.0
        is_16 = bool(re.search(r"16\d{2}", name)) and sm == 7.5
        if mem_gb < 4 or sm < 5.3:
            return "cpu", False
        if sm == 6.1 or is_16:
            return "cuda:0", False
        return "cuda:0", sm > 6.1

    def _construct_pipeline(self, model_path: str,
                            index_path: Optional[str]):
        """Construct infer.rtrvc.RVC (verified API) or a generic fork."""
        device, is_half = self._device_and_half()
        # Client precision tier: auto = official rule; fp16/fp32
        # force the dtype on CUDA (cpu fallback stays cpu).
        if device.startswith("cuda"):
            if self._precision_mode == "fp16":
                is_half = True
            elif self._precision_mode == "fp32":
                is_half = False
        self._precision = ("fp16" if is_half else
                           "fp32" if device.startswith("cuda") else "cpu")
        # A present-but-unusable GPU (official rule sends it to CPU)
        # is the abnormal case the client should warn about.
        try:
            import torch
            self._precision_ok = not (
                device == "cpu" and torch.cuda.is_available())
        except Exception:  # noqa: BLE001
            self._precision_ok = True
        config = SimpleNamespace(device=device, is_half=is_half)
        index = index_path if (index_path and os.path.isfile(index_path)) else ""
        last = self._pipeline  # reuse HuBERT/RMVPE across model switches
        if last is not None and bool(getattr(last, "is_half", is_half)) != is_half:
            # Precision tier changed: reused HuBERT weights keep the
            # old dtype and inference dies on a dtype mismatch.
            last = None
        try:
            pipeline = self._pipeline_cls(
                0,          # key (pitch shift semitones, updated per config)
                0.0,        # formant shift (updated per config)
                model_path,
                index,
                0.75 if index else 0.0,   # index_rate (updated per config)
                config,
                last,
            )
        except TypeError:
            # Generic fork with a no-arg constructor + load methods.
            pipeline = self._pipeline_cls()
            loaded = False
            for attr, args in (
                ("get_vc", (0, model_path, index_path)),
                ("load_model", (model_path, index_path)),
                ("set_model", (model_path, index_path)),
                ("load", (model_path,)),
            ):
                fn = getattr(pipeline, attr, None)
                if not callable(fn):
                    continue
                fn(*[a for a in args if a is not None]
                   if attr != "get_vc" else args)
                loaded = True
                break
            if not loaded:
                raise RuntimeError("管线无模型加载方法")
            return pipeline
        # infer.rtrvc.RVC.__init__ swallows exceptions; verify it worked.
        if getattr(pipeline, "net_g", None) is None or \
                not hasattr(pipeline, "tgt_sr"):
            raise RuntimeError(
                "RVC 构造未完成 (net_g/tgt_sr 缺失), 见服务端日志中的"
                "包内 traceback; 常见原因: 依赖缺失或模型不兼容")
        return pipeline

    def process_audio(self, pcm: bytes, config: dict,
                      sample_rate: int = 48000) -> Tuple[bytes, dict]:
        with self._lock:
            return self._process_locked(pcm, config, sample_rate)

    def _process_locked(self, pcm, config, sample_rate):
        mode = str(config.get("precision_mode", "auto") or "auto").lower()
        if mode not in ("auto", "fp16", "fp32"):
            mode = "auto"
        if mode != self._precision_mode:
            self._precision_mode = mode
            log.info("precision_mode -> %s, reloading pipeline", mode)
            if self.model_path:
                self._set_model_locked(self.model_path, self.index_path)
        self._ensure_loaded()
        if self._mode != "rvc" or self._pipeline is None:
            out, stats = self._fallback.process_audio(pcm, config, sample_rate)
            stats["engine"] = self.name
            stats["engine_status"] = self.status()
            return out, stats
        out_rate = resolve_output_rate(config, sample_rate)
        started = time.perf_counter()
        try:
            out_samples = self._infer_chunk(
                pcm, config, sample_rate, out_rate)
            if out_samples.size == 0 or not np.all(np.isfinite(out_samples)):
                raise RuntimeError("RVC 推理返回空/非有限音频")
            self._inference_verified = True
            # Noise gate: inference ran (buffer continuity), but
            # silence must not come out as synthesised hiss.
            level_db = input_rms_db(pcm)
            try:
                threshold_db = float(config.get("response_threshold", -40.0))
            except (TypeError, ValueError):
                threshold_db = -40.0
            out_samples = self._deesser.process(out_samples, out_rate)
            out_samples = self._gate.apply(
                out_samples, level_db, threshold_db, out_rate)
            if getattr(self, "_fx", None) is None:
                from server.fx_rack import FxRack
                self._fx = FxRack()
            out_samples = self._fx.process(out_samples, config, out_rate)
            pcm_out = (np.clip(out_samples, -1.0, 1.0)
                       * 32767.0).astype("<i2").tobytes()
            return pcm_out, {
                "sample_rate": out_rate,
                "inference_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "engine": self.name,
                "engine_status": self.status(),
                "input_rms_db": round(float(level_db), 2),
                "gate_gain": round(float(self._gate.gain), 3),
                "deesser_gain": round(float(self._deesser.last_gain), 3),
                "articulation_enabled": bool(self._articulation_enabled),
                "articulation_active": bool(self._articulation_active),
                "extensions_seen": sorted(
                    (config.get("extensions") or {}).keys()),
            }
        except Exception as exc:  # noqa: BLE001 - never break the stream
            log.exception("RVC inference failed; passthrough this chunk")
            self._mode = "passthrough"
            self._reason = (f"RVC 推理异常, 已回退直通引擎: {exc}\n"
                            + traceback.format_exc(limit=3))
            out, stats = self._fallback.process_audio(pcm, config, sample_rate)
            stats["engine"] = self.name
            stats["engine_status"] = self.status()
            return out, stats


    def _articulation_state(self, config: dict, context_frames: int):
        """Resolve the 咬字 pad for this chunk.

        Returns the prepared pad (or None).  Updates
        _articulation_enabled/_active/_reason and logs loudly once
        per state change: enabled-but-missing-pad must never look
        like articulation is working.
        """
        enabled = bool(config.get("articulation_enabled", False))
        self._articulation_enabled = enabled
        if not enabled:
            self._articulation_active = False
            self._articulation_reason = "咬字未启用"
            self._articulation_primed = False
            return None
        context_samples = int(context_frames) * 160
        if context_samples <= 0:
            reason = ("咬字已启用但额外推理时长为 0, 未生效: "
                      "请把额外推理时长调到 0 秒以上")
            self._articulation_active = False
            self._articulation_reason = reason
            self._log_articulation_once(("no-context",), reason)
            return None
        if not self.package_root:
            reason = "咬字已启用但未设置 RVC 包目录, 未生效"
            self._articulation_active = False
            self._articulation_reason = reason
            self._log_articulation_once(("no-root",), reason)
            return None
        path = Path(self.package_root).joinpath(*ARTICULATION_PAD_RELATIVE)
        try:
            mtime = path.stat().st_mtime
        except OSError:
            reason = (f"咬字已启用但干声文件不存在, 未生效: {path} "
                      "(请在客户端点「录制干声」录制并上传)")
            self._articulation_active = False
            self._articulation_reason = reason
            self._log_articulation_once(("missing", str(path)), reason)
            return None
        key = (str(path), mtime, context_samples)
        if key != self._articulation_pad_key:
            try:
                pad = prepare_articulation_pad(
                    load_articulation_wave16k(path), context_samples)
            except Exception as exc:  # noqa: BLE001 - report, don't fake
                reason = f"咬字干声加载失败, 未生效: {exc}"
                self._articulation_active = False
                self._articulation_reason = reason
                self._log_articulation_once(("load-failed", key), reason)
                return None
            self._articulation_pad = pad
            self._articulation_pad_key = key
            # New/changed pad or context: re-prime like a reset.
            self._articulation_primed = False
            self._buffer_16k = np.zeros(0, dtype=np.float32)
            self._sola_buffer = None
            log.info("咬字干声已加载: %s (上下文 %.2f 秒, 常驻 %.2f 秒)",
                     path, context_samples / 16000.0,
                     articulation_resident_samples(context_samples)
                     / 16000.0)
        self._articulation_reason = f"咬字已生效 (干声 {path.name})"
        return self._articulation_pad

    def _log_articulation_once(self, key, reason: str) -> None:
        if key != self._articulation_logged_key:
            self._articulation_logged_key = key
            log.warning(reason)

    @staticmethod
    def _symmetric_net_g_infer(net_g, pad_frames):
        """net_g.infer with symmetric vocoder context (stage 3).

        The package decodes z cropped to exactly the return length,
        so the HiFiGAN decoder sees a hard edge on both sides.
        This keeps pad_frames of context on each side of the
        decoder input and crops the decoded audio back, mirroring
        the reference dec_left/right_pad approach.  Only installed
        while the client toggle is on; off = package behaviour.
        """
        import torch
        orig_infer = net_g.infer

        def infer(phone, phone_lengths, pitch=None, nsff0=None,
                  sid=None, skip_head=None, return_length=None,
                  return_length2=None, *args, **kwargs):
            # Positional layouts differ f0 / no-f0; normalise.
            if sid is None and args:
                sid = args[0]
            if skip_head is None or return_length is None:
                return orig_infer(phone, phone_lengths, pitch, nsff0,
                                  sid, skip_head, return_length,
                                  return_length2)
            head = int(skip_head); length = int(return_length)
            length2 = int(return_length2 or length)
            g = net_g.emb_g(sid).unsqueeze(-1)
            flow_head = max(head - 24, 0)
            dec_head = head - flow_head
            left = min(pad_frames, dec_head)
            m_p, logs_p, x_mask = net_g.enc_p(
                phone, pitch, phone_lengths, flow_head)
            z_p = (m_p + torch.exp(logs_p) * torch.randn_like(m_p)
                   * 0.66666) * x_mask
            z = net_g.flow(z_p, x_mask, g=g, reverse=True)
            total = z.shape[2]
            right = max(0, min(pad_frames,
                               total - (dec_head + length)))
            z = z[:, :, dec_head - left: dec_head + length + right]
            x_mask = x_mask[:, :, dec_head - left:
                            dec_head + length + right]
            if nsff0 is not None:
                nsff0 = nsff0[:, head - left: head + length + right]
            # Scale n_res by the same formant factor as length2.
            ratio = length2 / length if length else 1.0
            n_res = int(round((length + left + right) * ratio))
            o = net_g.dec(z * x_mask, nsff0, g=g, n_res=n_res)
            upp = o.shape[2] // max(1, (length + left + right))
            start = int(round(left * ratio)) * upp
            want = length2 * upp
            o = o[:, :, start:start + want]
            return o, x_mask, (z, z_p, m_p, logs_p)
        return infer

    def _infer_chunk(self, pcm: bytes, config: dict,
                     sample_rate: int, out_rate: int) -> np.ndarray:
        """One streaming block through infer.rtrvc.RVC.infer.

        Framing mirrors the package's realtime_gui: the 16 kHz input
        window is extra context + block + crossfade + search frames
        (emission delayed by the crossfade+search future frames),
        advancing exactly one block per chunk; ``skip_head`` /
        ``return_length`` are in 10 ms units.  The pipeline returns
        block+crossfade+search frames starting contiguous with the
        previous emitted block's end; :func:`sola_crossfade` aligns
        and blends its head against the previous future buffer, and
        exactly one block is emitted.
        """
        import torch
        pipeline = self._pipeline
        # Per-config parameter updates (cheap setters on the pipeline).
        pitch = int(round(float(config.get("pitch_semitones", 0) or 0)))
        formant = float(config.get("gender_factor", 0) or 0) * 2.0
        index_rate = float(config.get("index_rate", 0.75) or 0)
        if getattr(pipeline, "f0_up_key", None) != pitch:
            pipeline.change_key(pitch)
        if getattr(pipeline, "formant_shift", None) != formant:
            pipeline.change_formant(formant)
        if self.index_path and \
                abs(float(getattr(pipeline, "index_rate", 0)) - index_rate) > 1e-6:
            pipeline.change_index_rate(index_rate)

        samples = (np.frombuffer(pcm[:len(pcm) - len(pcm) % 2],
                                 dtype="<i2").astype(np.float32) / 32768.0)
        samples16 = _resample(samples, int(sample_rate), 16000)
        block_16k = max(160, int(round(samples16.size / 160.0)) * 160)
        block_frames = block_16k // 160
        # Normalise to exactly one block so the window advances by
        # exactly block_16k per chunk despite resampler rounding.
        if samples16.size > block_16k:
            samples16 = samples16[:block_16k]
        elif samples16.size < block_16k:
            samples16 = np.pad(samples16,
                               (0, block_16k - samples16.size))
        # Emitted block length at the downlink rate; block duration
        # in seconds is unchanged (sample_length semantics).
        block_len_out = max(
            1, int(round(samples.size * out_rate / int(sample_rate))))
        cf, search, cf_frames, search_frames = sola_params(
            config, out_rate, block_len_out)
        extra_sec = float(config.get("extra_inference_time", 0.25) or 0)
        context_frames = int(round(extra_sec * 100))
        context_frames = max(0, min(context_frames, 200))
        # SOLA/rolling state is only valid for one framing; reset on
        # change (model switches reset in set_model).
        articulation_enabled = bool(
            config.get("articulation_enabled", False))
        symmetric = bool(config.get("symmetric_context", False))
        if symmetric != getattr(self, "_symmetric_logged", False):
            self._symmetric_logged = symmetric
            log.info("symmetric_context -> %s", symmetric)
        sola_key = (cf, search, context_frames, int(sample_rate),
                    samples.size, out_rate, block_len_out,
                    articulation_enabled, symmetric)
        if sola_key != self._sola_key:
            self._sola_key = sola_key
            self._sola_buffer = None
            self._buffer_16k = np.zeros(0, dtype=np.float32)
            if getattr(self, '_deesser', None) is not None:
                self._deesser.reset()
            self._articulation_primed = False
        # Resolve the pad before building the window: a new pad
        # resets the rolling buffer (re-prime), like a model switch.
        pad = self._articulation_state(config, context_frames)
        sym_pad = 8 if symmetric else 0  # 80 ms each side
        future_frames = cf_frames + search_frames + sym_pad
        total = (context_frames + block_frames + future_frames) * 160
        combined = np.concatenate([self._buffer_16k, samples16])
        if combined.size < total:
            # Initially (or after a reset) the context+future history
            # does not exist yet: zero-pad the front, so emission
            # starts delayed by crossfade+search frames.
            window = np.concatenate(
                [np.zeros(total - combined.size, dtype=np.float32),
                 combined])
        else:
            window = combined[-total:]
        # Keep context+future frames; appending the next block then
        # advances the window by exactly one block.
        keep = (context_frames + future_frames) * 160
        self._buffer_16k = window[block_16k:] if keep \
            else np.zeros(0, dtype=np.float32)
        if pad is not None:
            # Pin into the inferred window only; the rolling buffer
            # above keeps real mic history for the unpinned half.
            window = apply_articulation_pad(
                window, pad, context_frames * 160,
                initial=not self._articulation_primed)
            self._articulation_primed = True
            self._articulation_active = True
        else:
            self._articulation_active = False

        device = getattr(pipeline, "device", "cpu")
        input_wav = torch.from_numpy(np.ascontiguousarray(window)).to(device)
        f0_method = str(config.get("f0_method", "rmvpe") or "rmvpe").lower()
        if f0_method not in ("pm", "rmvpe", "fcpe"):
            f0_method = "rmvpe"
        # block_frame_16k stays the block size (the argument as
        # live-verified against infer.rtrvc.RVC on 2026-12-14/15);
        # the package source is not in this repo to re-check whether
        # f0 framing wants total input frames instead.
        net_g = getattr(pipeline, "net_g", None)
        orig_net_g_infer = getattr(net_g, "infer", None)
        symmetric = symmetric and getattr(pipeline, "if_f0", 1) == 1
        if symmetric and net_g is not None and orig_net_g_infer:
            net_g.infer = self._symmetric_net_g_infer(net_g, sym_pad)
        try:
            result = pipeline.infer(
                input_wav,
                block_16k,
                context_frames,                              # skip_head
                block_frames + cf_frames + search_frames,    # return_length
                f0_method,
            )
        finally:
            if symmetric and net_g is not None and orig_net_g_infer:
                net_g.infer = orig_net_g_infer
        if hasattr(result, "detach"):
            out = result.detach().float().cpu().numpy().reshape(-1)
        else:
            out = np.asarray(result, dtype=np.float32).reshape(-1)
        tgt_sr = int(getattr(pipeline, "tgt_sr", out_rate))
        out = _resample(out, tgt_sr, out_rate)
        # Trim the extended output, then SOLA down to one block.
        # (Short output degrades inside sola_crossfade; padding here
        # would inject silence into the emitted block.)
        extended_len = block_len_out + cf + search
        if out.size > extended_len:
            out = out[:extended_len]
        out, self._sola_buffer = sola_crossfade(
            self._sola_buffer, out, block_len_out, cf, search)
        loudness = float(config.get("loudness_factor", 1.0) or 1.0)
        return (out * loudness).astype(np.float32)

    def preload(self) -> None:
        """Import the pipeline class ahead of the first audio block.

        First-block lazy import took ~4 s live (torch/faiss/infer),
        during which realtime blocks filled the bounded input queue
        and the oldest were dropped.  The package ships no model, so
        model selection cannot be relied on to warm this up first;
        the server calls this in a background thread at startup.
        Model construction/warmup still happens in set_model.
        """
        with self._lock:
            self._ensure_loaded()

    def reset_stream(self) -> None:
        """Clear per-stream state for a new session (phase 1).

        Rolling context, SOLA buffer, gate/de-esser envelopes and
        articulation priming belong to one realtime stream; a
        reconnected session must re-prime instead of concatenating
        onto the previous session's audio.  Model, pipeline and all
        inference parameters are untouched.
        """
        with self._lock:
            self._buffer_16k = np.zeros(0, dtype=np.float32)
            self._sola_buffer = None
            self._sola_key = None
            self._gate.reset()
            self._deesser.reset()
            self._articulation_primed = False
            self._articulation_active = False

    def close(self) -> None:
        close = getattr(self._pipeline, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                log.exception("pipeline close failed")
        self._fallback.close()

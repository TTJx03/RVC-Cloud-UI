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
``config["extensions"]`` hook is forwarded untouched; the 咬字
algorithm is not implemented here (reserved extension point only).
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
    from server.engine import PassthroughEngine
except ImportError:  # running inside the server package directory
    from engine import PassthroughEngine  # type: ignore[no-redef]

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
        self.model_path: Optional[str] = None
        self.index_path: Optional[str] = None
        self._model_loaded = False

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
        }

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
            self.model_path = model_path
            self.index_path = index_path
            self._model_loaded = False
            self._buffer_16k = np.zeros(0, dtype=np.float32)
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
                dummy = np.zeros(48000 // 4, dtype="<i2").tobytes()
                out = self._infer_chunk(dummy, {}, 48000)
                self._buffer_16k = np.zeros(0, dtype=np.float32)
                if out.size and np.all(np.isfinite(out)):
                    self._inference_verified = True
            except Exception as exc:  # noqa: BLE001
                log.warning("RVC warmup failed (will retry on audio): %s", exc)
            self._reason = (
                f"RVC 管线 {self._pipeline_kind} 已加载模型 "
                f"{os.path.basename(model_path)}"
                f" (tgt_sr={getattr(pipeline, 'tgt_sr', '?')}, "
                f"{self._torch_info})")
            log.info(self._reason)

    def _construct_pipeline(self, model_path: str,
                            index_path: Optional[str]):
        """Construct infer.rtrvc.RVC (verified API) or a generic fork."""
        import torch
        cuda = torch.cuda.is_available()
        config = SimpleNamespace(
            device="cuda:0" if cuda else "cpu",
            is_half=bool(cuda),
        )
        index = index_path if (index_path and os.path.isfile(index_path)) else ""
        last = self._pipeline  # reuse HuBERT/RMVPE across model switches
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
        self._ensure_loaded()
        if self._mode != "rvc" or self._pipeline is None:
            out, stats = self._fallback.process_audio(pcm, config, sample_rate)
            stats["engine"] = self.name
            stats["engine_status"] = self.status()
            return out, stats
        started = time.perf_counter()
        try:
            out_samples = self._infer_chunk(pcm, config, sample_rate)
            if out_samples.size == 0 or not np.all(np.isfinite(out_samples)):
                raise RuntimeError("RVC 推理返回空/非有限音频")
            self._inference_verified = True
            pcm_out = (np.clip(out_samples, -1.0, 1.0)
                       * 32767.0).astype("<i2").tobytes()
            return pcm_out, {
                "inference_ms": round(
                    (time.perf_counter() - started) * 1000.0, 3),
                "engine": self.name,
                "engine_status": self.status(),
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

    def _infer_chunk(self, pcm: bytes, config: dict,
                     sample_rate: int) -> np.ndarray:
        """One streaming block through infer.rtrvc.RVC.infer.

        Framing mirrors the package's realtime_gui: a rolling 16 kHz
        buffer of (extra context + block); ``skip_head``/``return_length``
        are in 10 ms units.  SOLA crossfade is left to the client's
        fade settings; here we return exactly one block.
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
        samples16 = _resample_linear(samples, int(sample_rate), 16000)
        block_16k = max(160, int(round(samples16.size / 160.0)) * 160)
        extra_sec = float(config.get("extra_inference_time", 0.5) or 0)
        extra_16k = int(round(extra_sec * 100)) * 160
        extra_16k = max(0, min(extra_16k, 16000 * 2))
        self._buffer_16k = np.concatenate([self._buffer_16k, samples16])
        total = extra_16k + block_16k
        if self._buffer_16k.size < total:
            pad = np.zeros(total - self._buffer_16k.size, dtype=np.float32)
            window = np.concatenate([pad, self._buffer_16k])
        else:
            window = self._buffer_16k[-total:]
        # Keep only the context the next block needs.
        self._buffer_16k = self._buffer_16k[-extra_16k:] if extra_16k else \
            np.zeros(0, dtype=np.float32)

        device = getattr(pipeline, "device", "cpu")
        input_wav = torch.from_numpy(np.ascontiguousarray(window)).to(device)
        f0_method = str(config.get("f0_method", "rmvpe") or "rmvpe").lower()
        if f0_method not in ("pm", "rmvpe", "fcpe"):
            f0_method = "rmvpe"
        result = pipeline.infer(
            input_wav,
            block_16k,
            extra_16k // 160,      # skip_head (10 ms units)
            block_16k // 160,      # return_length (10 ms units)
            f0_method,
        )
        if hasattr(result, "detach"):
            out = result.detach().float().cpu().numpy().reshape(-1)
        else:
            out = np.asarray(result, dtype=np.float32).reshape(-1)
        tgt_sr = int(getattr(pipeline, "tgt_sr", sample_rate))
        out = _resample_linear(out, tgt_sr, int(sample_rate))
        # Trim/pad to exactly the input chunk length for the client.
        if out.size > samples.size:
            out = out[:samples.size]
        elif out.size < samples.size:
            out = np.pad(out, (0, samples.size - out.size))
        loudness = float(config.get("loudness_factor", 1.0) or 1.0)
        return (out * loudness).astype(np.float32)

    def close(self) -> None:
        close = getattr(self._pipeline, "close", None)
        if callable(close):
            try:
                close()
            except Exception:  # noqa: BLE001
                log.exception("pipeline close failed")
        self._fallback.close()

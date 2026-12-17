"""Pluggable voice-conversion engine for the RVCLink server.

IMPORTANT — what is and is not bundled
--------------------------------------
This clean-room rebuild does **not** bundle real RVC inference.  Real
RVC needs the user's own RVC environment on the cloud host (PyTorch,
the RVC codebase / inference pipeline, HuBERT + RMVPE/FCPE weights and
the target ``.pth``/``.index`` model), which is far too large and
environment-specific to ship inside this source tree.

What ships here:

* :class:`PassthroughEngine` — the default.  It applies simple NumPy
  processing (response-threshold gating, pitch shift by resampling,
  gender-factor pitch offset, loudness scaling) so the whole streaming
  chain — protocol, upload, latency stats, client playback — is fully
  testable end to end without a GPU.
* An external-engine loader: point the ``RVC_ENGINE_MODULE``
  environment variable (or ``--engine-module``) at your own adapter
  inside your RVC environment and the server will use it instead.

External engine contract
------------------------
``RVC_ENGINE_MODULE`` accepts ``package.module:ClassName`` or
``/path/to/adapter.py:ClassName``.  The class is instantiated with no
arguments and must provide::

    process_audio(pcm: bytes, config: dict, sample_rate: int)
        -> bytes | (bytes, dict)     # int16 mono PCM in, int16 mono out
    # ``config["output_sample_rate"]`` (optional) requests the
    # downlink rate; report the actual rate as stats["sample_rate"].
    # Absent key = return at the input rate (old-client behavior).

and may optionally provide::

    set_model(model_path: str | None, index_path: str | None) -> None
    close() -> None

``config`` is the full CONFIG dict sent by the client (pitch, index
rate, f0 method, filter_radius, protect, sid, streaming parameters…),
so an RVC adapter can map it onto its pipeline directly.

Extension hook
--------------
``config`` may carry an ``"extensions"`` dict.  It is passed through to
the engine untouched.  Per the specification, the 咬字 (articulation)
algorithm is **not** implemented in this rebuild — this dict (and the
matching client-side hook in ``client/app.py``) is only the reserved
extension point for it.
"""

from __future__ import annotations

import importlib
import importlib.util
import logging
import os
import time
from typing import Optional, Tuple

import numpy as np

try:
    import soxr  # high-quality resampler (ships with librosa deps)
except ImportError:  # pragma: no cover - depends on cloud image
    soxr = None  # type: ignore[assignment]

log = logging.getLogger("rvc_server.engine")

ENGINE_ENV_VAR = "RVC_ENGINE_MODULE"


def resolve_output_rate(config: dict, input_rate: int) -> int:
    """Downlink sample rate requested via CONFIG ``output_sample_rate``.

    Backward compatible: old clients omit the key and get audio back
    at the input rate, exactly as before.  New clients request
    24000 (half the tunnel bytes of 48 kHz; 12 kHz Nyquist).
    Garbage / out-of-range values fall back to the input rate.
    """
    try:
        rate = int((config or {}).get("output_sample_rate") or 0)
    except (TypeError, ValueError):
        rate = 0
    if 8000 <= rate <= 48000:
        return rate
    return int(input_rate) if input_rate else 48000


def resample_float(samples: np.ndarray, src_sr: int,
                   dst_sr: int) -> np.ndarray:
    """Resample mono float audio, preserving duration (soxr/linear)."""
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
    n_out = max(1, int(round(samples.size * dst_sr / src_sr)))
    x_old = np.linspace(0.0, 1.0, samples.size, endpoint=False)
    x_new = np.linspace(0.0, 1.0, n_out, endpoint=False)
    return np.interp(x_new, x_old, samples).astype(np.float32)


def _f(config: dict, key: str, default: float) -> float:
    try:
        return float(config.get(key, default))
    except (TypeError, ValueError):
        return default


class PassthroughEngine:
    """Default engine: threshold gate + pitch/volume processing in NumPy."""

    name = "passthrough (numpy pitch/volume, no RVC inference)"

    def __init__(self) -> None:
        self.model_path: Optional[str] = None
        self.index_path: Optional[str] = None

    def set_model(self, model_path: Optional[str], index_path: Optional[str] = None) -> None:
        # Remembered for reporting; the passthrough engine cannot run the
        # model, and says so in its stats instead of pretending otherwise.
        self.model_path = model_path
        self.index_path = index_path
        log.info("model selected (passthrough engine): %s", model_path)

    def process_audio(
        self, pcm: bytes, config: dict, sample_rate: int = 48000
    ) -> Tuple[bytes, dict]:
        started = time.perf_counter()
        if len(pcm) % 2:
            pcm = pcm[:-1]
        samples = np.frombuffer(pcm, dtype="<i2").astype(np.float32) / 32768.0
        out_rate = resolve_output_rate(config, sample_rate)
        if samples.size == 0:
            return b"", {"inference_ms": 0.0, "engine": self.name,
                         "sample_rate": out_rate}

        # 响应阈值: gate blocks quieter than the threshold (dBFS).
        threshold_db = _f(config, "response_threshold", -40.0)
        rms = float(np.sqrt(np.mean(np.square(samples)))) if samples.size else 0.0
        rms_db = 20.0 * np.log10(rms) if rms > 1e-9 else -120.0
        if rms_db < threshold_db:
            out = np.zeros_like(samples)
        else:
            out = samples
            # 音调 (semitones) + 性别因子 (mapped to ±2 semitones here;
            # a real RVC adapter would use it for formant handling).
            semitones = _f(config, "pitch_semitones", 0.0) + 2.0 * _f(
                config, "gender_factor", 0.0
            )
            if abs(semitones) > 1e-6 and out.size > 8:
                out = self._pitch_shift(out, semitones)
            # 响度因子: simple gain, soft-clipped to avoid harsh clipping.
            gain = max(0.0, min(4.0, _f(config, "loudness_factor", 1.0)))
            if gain != 1.0:
                out = np.tanh(out * gain)

        # Duration-preserving rate conversion to the requested
        # downlink rate (no-op for old clients: out == input rate).
        out = resample_float(out, int(sample_rate), out_rate)
        pcm_out = (np.clip(out, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()
        stats = {
            "sample_rate": out_rate,
            "inference_ms": round((time.perf_counter() - started) * 1000.0, 3),
            "engine": self.name,
            "input_rms_db": round(float(rms_db), 2),
            "model": os.path.basename(self.model_path) if self.model_path else None,
            # Reserved extension point: config["extensions"] is passed to
            # external engines untouched.  No 咬字 logic lives here.
            "extensions_seen": sorted((config.get("extensions") or {}).keys()),
        }
        return pcm_out, stats

    @staticmethod
    def _pitch_shift(samples: np.ndarray, semitones: float) -> np.ndarray:
        """Pitch shift by resampling, then trim/pad back to input length.

        This changes pitch and duration together (chipmunk-style); it is
        only a chain-testing stand-in, not voice conversion.
        """
        ratio = 2.0 ** (semitones / 12.0)
        n = samples.size
        src_len = max(2, int(round(n * ratio)))
        if soxr is not None:
            try:
                # Arbitrary rate pair: n -> src_len samples.
                shifted = np.asarray(
                    soxr.resample(
                        np.ascontiguousarray(samples, dtype=np.float32),
                        n, src_len),
                    dtype=np.float32).reshape(-1)
            except Exception:  # noqa: BLE001 - never break the stream
                log.exception("soxr pitch shift failed; linear fallback")
                shifted = None
        else:
            shifted = None
        if shifted is None:
            src_pos = np.linspace(0, n - 1, src_len)
            shifted = np.interp(
                src_pos, np.arange(n), samples).astype(np.float32)
        if shifted.size >= n:
            return shifted[:n]
        return np.pad(shifted, (0, n - shifted.size))

    def preload(self) -> None:
        """Nothing to preload (stateless passthrough)."""

    def reset_stream(self) -> None:
        """No streaming state to reset (stateless passthrough)."""

    def close(self) -> None:
        pass


def load_external_engine(spec: str):
    """Instantiate an external engine from ``module:Class`` or ``path.py:Class``."""
    if ":" not in spec:
        raise ValueError(
            f"engine spec must be 'module:Class' or '/path/file.py:Class', got {spec!r}"
        )
    target, class_name = spec.rsplit(":", 1)
    if target.endswith(".py") or os.path.sep in target:
        module_spec = importlib.util.spec_from_file_location("rvc_external_engine", target)
        if module_spec is None or module_spec.loader is None:
            raise ImportError(f"cannot load engine file: {target}")
        module = importlib.util.module_from_spec(module_spec)
        module_spec.loader.exec_module(module)
    else:
        module = importlib.import_module(target)
    cls = getattr(module, class_name)
    engine = cls()
    if not hasattr(engine, "process_audio"):
        raise TypeError(f"{spec} has no process_audio() method")
    if not getattr(engine, "name", None):
        engine.name = f"external:{spec}"
    log.info("loaded external engine %s", spec)
    return engine


def create_engine(spec: Optional[str] = None,
                  package_root: Optional[str] = None):
    """Create the configured engine, falling back to passthrough.

    Priority: explicit ``spec`` / ``RVC_ENGINE_MODULE`` external
    adapter > ``package_root`` / ``RVC_PACKAGE_ROOT`` downloaded RVC
    package (see ``rvc_engine_adapter.py``; lazily loaded, falls back
    to passthrough with a precise status reason) > passthrough.

    A broken *explicit* external engine raises instead of silently
    falling back — silently streaming unconverted audio would be
    worse than failing loudly at startup.  The package adapter is
    different: the package layout is unverified until a live cloud
    test, so it reports its status instead of crashing the service.
    """
    spec = spec or os.environ.get(ENGINE_ENV_VAR, "").strip()
    if spec:
        return load_external_engine(spec)
    package_root = (package_root
                    or os.environ.get("RVC_PACKAGE_ROOT", "")).strip()
    if package_root:
        try:
            from server.rvc_engine_adapter import RVCPackageEngine
        except ImportError:
            from rvc_engine_adapter import RVCPackageEngine  # type: ignore
        return RVCPackageEngine(package_root)
    return PassthroughEngine()


def run_engine(engine, pcm: bytes, config: dict, sample_rate: int) -> Tuple[bytes, dict]:
    """Normalise engine return values to ``(pcm_bytes, stats_dict)``."""
    started = time.perf_counter()
    result = engine.process_audio(pcm, config, sample_rate)
    if isinstance(result, tuple):
        pcm_out, stats = result
        stats = dict(stats or {})
    else:
        pcm_out, stats = result, {}
    if not isinstance(pcm_out, (bytes, bytearray)):
        raise TypeError("engine process_audio must return bytes")
    stats.setdefault("inference_ms", round((time.perf_counter() - started) * 1000.0, 3))
    stats.setdefault("engine", getattr(engine, "name", type(engine).__name__))
    return bytes(pcm_out), stats

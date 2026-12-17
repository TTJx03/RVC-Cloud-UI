"""CUDA Graph on/off A/B on the live instance (2026-12-17).

Runs the server adapter directly with the articulation pad as
input, extreme preset framing, and reports inference ms + output
correlation between graph on/off.  Env RVC_CUDA_GRAPH is read by
tools.cuda_graph at call time, so toggling os.environ between
runs in one process works if the cache is cleared.
"""
from __future__ import annotations

import os
import sys
import time
import wave
from pathlib import Path

import numpy as np

INSTALL = Path("/root/autodl-tmp/rvc-cloud")
sys.path.insert(0, str(INSTALL / "src"))
sys.path.insert(0, str(INSTALL / "rvc-package/RVC20260718NvidiaEA"))

from server.rvc_engine_adapter import RVCPackageEngine  # noqa: E402

pad_path = (INSTALL / "rvc-package/RVC20260718NvidiaEA"
            / "rvc_articulation/articulation_pad.wav")
with wave.open(str(pad_path)) as w:
    sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
    raw = w.readframes(n)
x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
if ch > 1:
    x = x.reshape(-1, ch).mean(1)
idx = np.arange(0, len(x), sr / 16000)
voice16 = np.interp(idx, np.arange(len(x)), x).astype(np.float32)
voice16 = np.tile(voice16, 4)

CFG = {"sample_length": 0.05, "extra_inference_time": 0.5,
       "crossfade": 0.05, "sola_search_window": 20.0,
       "pitch_semitones": 12, "f0_method": "fcpe",
       "response_threshold": -60, "output_sample_rate": 32000,
       "loudness_factor": 0.6, "index_rate": 0, "gender_factor": 0,
       "articulation_enabled": True}

adapter = RVCPackageEngine(
    package_root=str(INSTALL / "rvc-package/RVC20260718NvidiaEA"))
print("set_model:", adapter.set_model(
    str(INSTALL / "models/SuanNai.pth"), None))


def run(label):
    adapter.reset_stream()
    block_n = 800  # 0.05 s @16k
    times, outs = [], []
    for i in range(200):
        seg = voice16[i * block_n:(i + 1) * block_n]
        pcm = (np.clip(seg, -1, 1) * 32767).astype("<i2").tobytes()
        t0 = time.perf_counter()
        out, stats = adapter.process_audio(pcm, CFG, 16000)
        times.append((time.perf_counter() - t0) * 1000)
        outs.append(np.frombuffer(out, dtype=np.int16).astype(np.float64))
    y = np.concatenate(outs)
    t = np.array(times[20:])  # skip warmup/capture
    print(f"{label}: wall p50={np.percentile(t,50):.2f}ms "
          f"p95={np.percentile(t,95):.2f}ms max={t.max():.2f}ms "
          f"first20max={max(times[:20]):.1f}ms rms={np.sqrt((y**2).mean()):.1f}")
    return y


os.environ.pop("RVC_CUDA_GRAPH", None)
y_off = run("graph_off")
os.environ["RVC_CUDA_GRAPH"] = "1"
y_on = run("graph_on ")
os.environ["RVC_CUDA_GRAPH"] = "0"
y_off2 = run("graph_off2")
for name, a, b in [("on_vs_off", y_on, y_off), ("off2_vs_off", y_off2, y_off)]:
    m = min(len(a), len(b))
    corr = np.corrcoef(a[:m], b[:m])[0, 1]
    print(name, "corr", round(float(corr), 5),
          "max_abs_diff", int(np.abs(a[:m] - b[:m]).max()))

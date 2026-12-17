"""Small-block artifact A/B on the live instance (2026-12-17).

Streams the articulation pad (real voice) as input at realtime
cadence under 极低延迟 / 平衡 configs, articulation on/off, captures
AUDIO_OUT and measures block-boundary discontinuity vs interior.
Run ON the instance; supersedes the user's session.
"""
from __future__ import annotations

import json
import socket
import sys
import threading
import time
import wave
from pathlib import Path

import numpy as np

INSTALL = Path("/root/autodl-tmp/rvc-cloud")
sys.path.insert(0, str(INSTALL / "src"))
from common import protocol as proto  # noqa: E402

token = (INSTALL / "token.txt").read_text().strip()
pad_path = (INSTALL / "rvc-package/RVC20260718NvidiaEA"
            / "rvc_articulation/articulation_pad.wav")
with wave.open(str(pad_path)) as w:
    sr, ch, n = w.getframerate(), w.getnchannels(), w.getnframes()
    raw = w.readframes(n)
x = np.frombuffer(raw, dtype=np.int16).astype(np.float32) / 32768
if ch > 1:
    x = x.reshape(-1, ch).mean(1)
# crude resample to 16 kHz
idx = np.arange(0, len(x), sr / 16000)
voice16 = np.interp(idx, np.arange(len(x)), x).astype(np.float32)
voice16 = np.tile(voice16, 3)  # ~15 s

CONFIGS = {
    "extreme_art_on": {"sample_length": 0.05, "extra_inference_time": 0.5,
                       "crossfade": 0.01, "sola_search_window": 5.0,
                       "fade_in_out": 5.0, "extra_frame": 0.0,
                       "articulation_enabled": True},
    "extreme_art_off": {"sample_length": 0.05, "extra_inference_time": 0.5,
                        "crossfade": 0.01, "sola_search_window": 5.0,
                        "fade_in_out": 5.0, "extra_frame": 0.0,
                        "articulation_enabled": False},
    "balance_art_on": {"sample_length": 0.25, "extra_inference_time": 1.0,
                       "crossfade": 0.05, "sola_search_window": 20.0,
                       "fade_in_out": 20.0, "extra_frame": 2.0,
                       "articulation_enabled": True},
    "balance_art_off": {"sample_length": 0.25, "extra_inference_time": 1.0,
                        "crossfade": 0.05, "sola_search_window": 20.0,
                        "fade_in_out": 20.0, "extra_frame": 2.0,
                        "articulation_enabled": False},
}
BASE = {"pitch_semitones": 12, "f0_method": "fcpe",
        "response_threshold": -60, "output_sample_rate": 32000,
        "loudness_factor": 0.6, "index_rate": 0, "gender_factor": 0}


def run(name, cfg):
    sock = socket.create_connection(("127.0.0.1", 8765), timeout=10)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    frames, lock, stop = [], threading.Lock(), threading.Event()

    def recv_loop():
        try:
            while not stop.is_set():
                f = proto.recv_message(sock)
                if f is None:
                    break
                with lock:
                    frames.append((time.perf_counter(), f[0], f[1], f[2]))
        except Exception:
            pass

    threading.Thread(target=recv_loop, daemon=True).start()

    def send(t, meta, binary=b""):
        proto.send_message(sock, t, meta, binary)

    def wait(t, timeout=30, count=1):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with lock:
                got = [f for f in frames if f[1] == t]
            if len(got) >= count:
                return got
            time.sleep(0.01)
        with lock:
            return [f for f in frames if f[1] == t]

    send(proto.HELLO, {"token": token, "client": "smallblock-bench"})
    wait(proto.READY, 10)
    send(proto.SET_MODEL, {"name": "SuanNai"})
    wait(proto.MODEL_STATE, 180)
    full = dict(BASE, **cfg)
    send(proto.CONFIG, {"config": full})
    wait(proto.STATS, 10)
    block_sec = cfg["sample_length"]
    block_n = int(16000 * block_sec)
    total_blocks = int(10 / block_sec)
    seq = 0
    t0 = time.perf_counter()
    for i in range(total_blocks):
        seq += 1
        seg = voice16[i * block_n:(i + 1) * block_n]
        pcm = (np.clip(seg, -1, 1) * 32767).astype("<i2").tobytes()
        send(proto.AUDIO_IN, {"seq": seq, "sample_rate": 16000,
                              "channels": 1, "client_ts": time.time()}, pcm)
        target = t0 + (i + 1) * block_sec
        time.sleep(max(0, target - time.perf_counter()))
    outs = wait(proto.AUDIO_OUT, 30, count=seq)
    stop.set(); sock.close()
    out_pcm = b"".join(f[3] for f in outs)
    Path(f"/tmp/smallblock-{name}.pcm").write_bytes(out_pcm)
    y = np.frombuffer(out_pcm, dtype=np.int16).astype(np.float64)
    block_out = int(32000 * block_sec)
    jumps, interior = [], []
    for b in range(1, len(outs)):
        pos = b * block_out
        if pos < len(y):
            jumps.append(abs(y[pos] - y[pos - 1]))
    d = np.abs(np.diff(y))
    interior = np.delete(d, [b * block_out - 1 for b in range(1, len(outs))
                             if b * block_out - 1 < len(d)])
    timings = [f[2].get("timing") or {} for f in outs]
    qw = [t.get("queue_wait_ms", 0) for t in timings]
    inf = [t.get("inference_ms", 0) for t in timings]
    arrivals = [f[0] for f in outs]
    gaps = np.diff(arrivals) * 1000 if len(arrivals) > 1 else np.array([0])
    return {
        "blocks": len(outs), "sent": seq,
        "boundary_jump_mean": round(float(np.mean(jumps)), 1) if jumps else None,
        "boundary_jump_p95": round(float(np.percentile(jumps, 95)), 1) if jumps else None,
        "interior_diff_mean": round(float(np.mean(interior)), 1),
        "interior_diff_p95": round(float(np.percentile(interior, 95)), 1),
        "queue_wait_p95_ms": round(float(np.percentile(qw, 95)), 2),
        "inference_p50_ms": round(float(np.percentile(inf, 50)), 2),
        "arrival_gap_p50_ms": round(float(np.percentile(gaps, 50)), 1),
        "arrival_gap_p95_ms": round(float(np.percentile(gaps, 95)), 1),
        "rms": round(float(np.sqrt((y ** 2).mean())), 1),
    }


results = {}
for name, cfg in CONFIGS.items():
    results[name] = run(name, cfg)
    print(name, json.dumps(results[name]), flush=True)
print(json.dumps(results, indent=1))

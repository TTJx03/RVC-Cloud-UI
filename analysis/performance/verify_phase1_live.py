"""Live phase-1 verification, run ON the cloud instance.

Reads the token from the install dir (never prints it), connects to
127.0.0.1:8765, selects the first available model, sends synthetic
0.26 s blocks at realtime cadence plus a burst, and prints the
per-block timing + STATS pipeline summary as JSON.

Usage (on instance):
    /root/miniconda3/bin/python verify_phase1_live.py \
        --install-dir /root/autodl-tmp/rvc-cloud
"""

from __future__ import annotations

import argparse
import json
import math
import socket
import struct
import sys
import threading
import time
from pathlib import Path


def main() -> int:
    parser = argparse.ArgumentParser()
    parser.add_argument("--install-dir", default="/root/autodl-tmp/rvc-cloud")
    parser.add_argument("--port", type=int, default=8765)
    args = parser.parse_args()
    install = Path(args.install_dir)
    sys.path.insert(0, str(install / "src"))
    from common import protocol as proto

    token = (install / "token.txt").read_text(encoding="utf-8").strip()
    sock = socket.create_connection(("127.0.0.1", args.port), timeout=10)
    sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    frames = []
    lock = threading.Lock()
    stop = threading.Event()

    def recv_loop():
        try:
            while not stop.is_set():
                frame = proto.recv_message(sock)
                if frame is None:
                    break
                with lock:
                    frames.append((time.perf_counter(), frame[0], frame[1]))
        except (OSError, proto.ProtocolError):
            pass

    threading.Thread(target=recv_loop, daemon=True).start()

    def send(msg_type, meta, binary=b""):
        proto.send_message(sock, msg_type, meta, binary)

    def wait(msg_type, timeout=30, count=1):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            with lock:
                got = [f for f in frames if f[1] == msg_type]
            if len(got) >= count:
                return got
            time.sleep(0.01)
        with lock:
            return [f for f in frames if f[1] == msg_type]

    send(proto.HELLO, {"token": token, "client": "phase1-verify"})
    ready = wait(proto.READY, timeout=10)
    if not ready:
        print(json.dumps({"ok": False, "error": "no READY"}))
        return 1
    ready_meta = ready[0][2]
    models = [m["name"] for m in ready_meta.get("models", [])
              if m.get("state") != "缺少.pth"]
    result = {
        "capabilities": ready_meta.get("capabilities"),
        "session_id": ready_meta.get("session_id"),
        "engine_status": ready_meta.get("engine_status"),
        "models": models,
    }
    if models:
        send(proto.SET_MODEL, {"name": models[0]})
        state = wait(proto.MODEL_STATE, timeout=180)
        result["model_state"] = state[0][2] if state else None
    send(proto.CONFIG, {"config": {
        "sample_length": 0.26, "extra_inference_time": 1.4,
        "pitch_semitones": 12, "f0_method": "fcpe",
        "response_threshold": -60, "output_sample_rate": 32000,
        "loudness_factor": 0.6, "index_rate": 0,
    }})
    wait(proto.STATS, timeout=10)

    # 0.26 s of 16 kHz voiced-like sine, realtime cadence x20, then
    # a 10-block burst + PING to prove the receiver is not blocked.
    block = b"".join(
        struct.pack("<h", int(12000 * math.sin(2 * math.pi * 180 * i / 16000)))
        for i in range(4160))
    seq = 0
    for _ in range(20):
        seq += 1
        send(proto.AUDIO_IN, {"seq": seq, "sample_rate": 16000,
                              "channels": 1, "client_ts": time.time()}, block)
        time.sleep(0.26)
    burst_start = seq
    for _ in range(10):
        seq += 1
        send(proto.AUDIO_IN, {"seq": seq, "sample_rate": 16000,
                              "channels": 1, "client_ts": time.time()}, block)
    ping_at = time.perf_counter()
    send(proto.PING, {"id": 99, "client_ts": time.time()})
    pongs = wait(proto.PONG, timeout=10)
    outs = wait(proto.AUDIO_OUT, timeout=30, count=seq)
    time.sleep(0.3)
    send(proto.CONFIG, {"config": {}})
    stats = wait(proto.STATS, timeout=10, count=2)
    stop.set()
    sock.close()

    timings = [m.get("timing") or {} for _t, _ty, m in outs]
    result.update({
        "ok": len(outs) == seq,
        "blocks_sent": seq,
        "blocks_out": len(outs),
        "seqs_ordered": [m.get("seq") for _t, _ty, m in outs]
                        == list(range(1, seq + 1)),
        "ping_rtt_ms_after_burst": (
            round((pongs[0][0] - ping_at) * 1000, 3) if pongs else None),
        "inference_ms_last10": [t.get("inference_ms") for t in timings[-10:]],
        "queue_wait_ms_max": max(
            (t.get("queue_wait_ms") or 0) for t in timings) if timings else None,
        "pipeline": stats[-1][2].get("pipeline") if stats else None,
    })
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    raise SystemExit(main())

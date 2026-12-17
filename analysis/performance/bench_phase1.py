"""Phase-1 cloud decoupling benchmark (synthetic, no GPU / no mic).

Runs the real TCP server + protocol with a fake engine whose
``process_audio`` sleeps a fixed delay, so the *architecture* (serial
vs producer/consumer) is measured, not model quality.  The same script
is run before and after the phase-1 change and the JSON outputs are
compared.  Synthetic results must not be quoted as real inference or
audio-quality numbers.

Usage:
    python3 analysis/performance/bench_phase1.py --label baseline \
        --out analysis/performance/baseline.json
"""

from __future__ import annotations

import argparse
import json
import socket
import sys
import threading
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "src"))

from common import protocol as proto  # noqa: E402
from server.rvc_server import create_server  # noqa: E402

BLOCK_BYTES = 4160 * 2  # 0.26 s of 16 kHz int16 mono (本地同款 block)


class SlowEngine:
    name = "slow-fake"

    def __init__(self, delay_s: float):
        self.delay_s = delay_s
        self.processed = []
        self._lock = threading.Lock()

    def set_model(self, model_path, index_path=None):
        pass

    def status(self):
        return {"mode": "fake"}

    def process_audio(self, pcm, config, sample_rate=48000):
        started = time.perf_counter()
        time.sleep(self.delay_s)
        with self._lock:
            self.processed.append(time.perf_counter())
        return pcm, {
            "sample_rate": sample_rate,
            "inference_ms": round((time.perf_counter() - started) * 1000, 3),
        }

    def close(self):
        pass


class BenchClient:
    def __init__(self, port: int):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.frames = []  # (recv_mono, type, meta)
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self.thread = threading.Thread(target=self._recv, daemon=True)
        self.thread.start()
        self.send(proto.HELLO, {"token": "", "client": "bench"})
        self.wait_for(proto.READY, timeout=5)

    def _recv(self):
        try:
            while not self._stop.is_set():
                frame = proto.recv_message(self.sock)
                if frame is None:
                    break
                msg_type, meta, _binary = frame
                with self._lock:
                    self.frames.append((time.perf_counter(), msg_type, meta))
        except (OSError, proto.ProtocolError):
            pass

    def send(self, msg_type, meta, binary=b""):
        proto.send_message(self.sock, msg_type, meta, binary)

    def send_audio(self, seq):
        self.send(proto.AUDIO_IN,
                  {"seq": seq, "sample_rate": 16000, "channels": 1,
                   "client_ts": time.time()},
                  b"\x01\x00" * (BLOCK_BYTES // 2))

    def snapshot(self):
        with self._lock:
            return list(self.frames)

    def wait_for(self, msg_type, timeout=10, count=1):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            got = [f for f in self.snapshot() if f[1] == msg_type]
            if len(got) >= count:
                return got
            time.sleep(0.002)
        return [f for f in self.snapshot() if f[1] == msg_type]

    def close(self):
        self._stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


def percentile(values, pct):
    if not values:
        return None
    ordered = sorted(values)
    idx = min(len(ordered) - 1,
              max(0, int(round(pct / 100.0 * (len(ordered) - 1)))))
    return round(ordered[idx], 3)


def run_scenario(name, engine_delay, send_plan, drain_timeout=8.0):
    """send_plan: list of (delay_before_send_s, action) action=seq|'ping'."""
    engine = SlowEngine(engine_delay)
    server = create_server(host="127.0.0.1", port=0, token="",
                           models_dir=Path("/tmp/bench-models"),
                           engine=engine)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    client = BenchClient(port)
    sent_at = {}
    ping_sent_at = None
    try:
        for delay, action in send_plan:
            if delay:
                time.sleep(delay)
            if action == "ping":
                ping_sent_at = time.perf_counter()
                client.send(proto.PING, {"id": 1, "client_ts": time.time()})
            else:
                sent_at[action] = time.perf_counter()
                client.send_audio(action)
        last_send = max(sent_at.values()) if sent_at else ping_sent_at
        # Drain: wait until outputs stop growing or timeout.
        deadline = time.perf_counter() + drain_timeout
        last_count, stable_since = -1, time.perf_counter()
        while time.perf_counter() < deadline:
            count = len([f for f in client.snapshot()
                         if f[1] == proto.AUDIO_OUT])
            if count != last_count:
                last_count, stable_since = count, time.perf_counter()
            elif time.perf_counter() - stable_since > 0.6:
                break
            time.sleep(0.01)
        frames = client.snapshot()
    finally:
        client.close()
        server.shutdown()
        server.server_close()

    outs = [(t, m) for t, ty, m in frames if ty == proto.AUDIO_OUT]
    pongs = [t for t, ty, m in frames if ty == proto.PONG]
    stats = [m for t, ty, m in frames if ty == proto.STATS]
    latencies = [(t - sent_at[m["seq"]]) * 1000
                 for t, m in outs if m.get("seq") in sent_at]
    return {
        "scenario": name,
        "engine_delay_ms": round(engine_delay * 1000, 1),
        "blocks_sent": len(sent_at),
        "blocks_out": len(outs),
        "seqs_out": [m.get("seq") for _t, m in outs],
        "ordered": [m.get("seq") for _t, m in outs]
                   == sorted(m.get("seq") for _t, m in outs),
        "ping_rtt_ms": (round((pongs[0] - ping_sent_at) * 1000, 3)
                        if pongs and ping_sent_at else None),
        "block_latency_ms": {
            "p50": percentile(latencies, 50),
            "p95": percentile(latencies, 95),
            "max": round(max(latencies), 3) if latencies else None,
        },
        "drain_after_last_send_ms": (
            round((outs[-1][0] - last_send) * 1000, 3) if outs else None),
        "last_stats_pipeline": (stats[-1].get("pipeline")
                                if stats else None),
    }


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--label", default="run")
    parser.add_argument("--out", default="")
    args = parser.parse_args()

    results = [
        # Normal: inference 20 ms, block every 60 ms (faster than the
        # real 260 ms cadence, still comfortably realtime).
        run_scenario("normal", 0.020,
                     [(0.06, i) for i in range(1, 21)] + [(0, "ping")]),
        # Burst: 10 blocks arrive at once (network stall release),
        # then a PING.  Serial server: PONG waits behind 10 inferences.
        run_scenario("burst_then_ping", 0.050,
                     [(0, i) for i in range(1, 11)] + [(0, "ping")]),
        # Sustained overload: inference 80 ms, block every 20 ms.
        run_scenario("sustained_overload", 0.080,
                     [(0.02, i) for i in range(1, 31)]),
    ]
    payload = {"label": args.label, "synthetic": True,
               "note": "fake engine sleep; architecture only, "
                       "not real RVC inference or audio quality",
               "results": results}
    text = json.dumps(payload, ensure_ascii=False, indent=2)
    print(text)
    if args.out:
        Path(args.out).write_text(text + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

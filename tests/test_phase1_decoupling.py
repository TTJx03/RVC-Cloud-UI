"""Phase-1 cloud producer/consumer decoupling tests.

Synthetic slow/failing engines against the real TCP server + protocol.
These prove architecture behaviour (receiver not blocked by inference,
bounded queues, ordering, session isolation, timing fields), not real
RVC inference or audio quality.
"""

import socket
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from common import protocol as proto
from server.rvc_server import _JobQueue, _OutQueue, _percentile, create_server

BLOCK = b"\x01\x00" * 4160  # 0.26 s @ 16 kHz int16


class FakeEngine:
    name = "fake"

    def __init__(self, delay=0.0, fail_seqs=()):
        self.delay = delay
        self.fail_seqs = set(fail_seqs)
        self.calls = []
        self.resets = 0
        self.models_set = []
        self._lock = threading.Lock()

    def set_model(self, model_path, index_path=None):
        with self._lock:
            self.models_set.append(model_path)

    def preload(self):
        with self._lock:
            self.preloads = getattr(self, "preloads", 0) + 1

    def reset_stream(self):
        with self._lock:
            self.resets += 1

    def status(self):
        return {"mode": "fake"}

    def process_audio(self, pcm, config, sample_rate=48000):
        # First int16 sample encodes the seq in these tests.
        seq = int.from_bytes(pcm[:2], "little", signed=True)
        started = time.perf_counter()
        if self.delay:
            time.sleep(self.delay)
        with self._lock:
            self.calls.append(seq)
        if seq in self.fail_seqs:
            raise RuntimeError(f"boom seq={seq}")
        return pcm, {"sample_rate": sample_rate,
                     "inference_ms": round(
                         (time.perf_counter() - started) * 1000, 3)}

    def close(self):
        pass


def block_for(seq):
    return seq.to_bytes(2, "little", signed=True) + BLOCK[2:]


class RawClient:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=10)
        self.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        self.frames = []
        self._lock = threading.Lock()
        self._stop = threading.Event()
        threading.Thread(target=self._recv, daemon=True).start()
        self.send(proto.HELLO, {"token": "", "client": "test"})
        ready = self.wait_for(proto.READY, timeout=5)
        assert ready, "no READY"
        self.ready = ready[0][2]

    def _recv(self):
        try:
            while not self._stop.is_set():
                frame = proto.recv_message(self.sock)
                if frame is None:
                    break
                with self._lock:
                    self.frames.append(
                        (time.perf_counter(), frame[0], frame[1]))
        except (OSError, proto.ProtocolError):
            pass

    def send(self, msg_type, meta, binary=b""):
        proto.send_message(self.sock, msg_type, meta, binary)

    def audio(self, seq):
        self.send(proto.AUDIO_IN,
                  {"seq": seq, "sample_rate": 16000, "channels": 1,
                   "client_ts": time.time()}, block_for(seq))

    def snapshot(self):
        with self._lock:
            return list(self.frames)

    def wait_for(self, msg_type, timeout=5, count=1):
        deadline = time.perf_counter() + timeout
        while time.perf_counter() < deadline:
            got = [f for f in self.snapshot() if f[1] == msg_type]
            if len(got) >= count:
                return got
            time.sleep(0.002)
        return [f for f in self.snapshot() if f[1] == msg_type]

    def audio_outs(self):
        return [(t, m) for t, ty, m in self.snapshot()
                if ty == proto.AUDIO_OUT]

    def close(self):
        self._stop.set()
        try:
            self.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        self.sock.close()


class Phase1ServerCase(unittest.TestCase):
    engine_delay = 0.0
    queue_blocks = 12

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.engine = FakeEngine(delay=self.engine_delay)
        self.server = create_server(
            host="127.0.0.1", port=0, token="",
            models_dir=Path(self.tmp.name) / "models",
            engine=self.engine, audio_queue_blocks=self.queue_blocks)
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever,
                         daemon=True).start()
        self.clients = []

    def tearDown(self):
        for client in self.clients:
            client.close()
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def client(self):
        c = RawClient(self.port)
        self.clients.append(c)
        return c


class TestEnginePreload(Phase1ServerCase):
    def test_preload_called_at_server_start(self):
        # Live 2026-12-17: first-block lazy pipeline import (~4 s)
        # filled the bounded queue and dropped blocks; the package
        # ships no model so SET_MODEL cannot warm it first.
        deadline = time.time() + 2.0
        while time.time() < deadline:
            with self.engine._lock:
                if getattr(self.engine, "preloads", 0) >= 1:
                    break
            time.sleep(0.01)
        self.assertGreaterEqual(getattr(self.engine, "preloads", 0), 1)


class TestReceiverNotBlocked(Phase1ServerCase):
    engine_delay = 0.05

    def test_ping_overtakes_burst_inference(self):
        c = self.client()
        for seq in range(1, 11):
            c.audio(seq)
        ping_at = time.perf_counter()
        c.send(proto.PING, {"id": 7, "client_ts": time.time()})
        pongs = c.wait_for(proto.PONG, timeout=5)
        self.assertTrue(pongs, "no PONG")
        pong_rtt_ms = (pongs[0][0] - ping_at) * 1000
        # Serial server measured 504 ms here (baseline.json); the
        # decoupled receiver+priority control lane must answer while
        # inference is still chewing the burst.
        self.assertLess(pong_rtt_ms, 150)
        outs = c.wait_for(proto.AUDIO_OUT, timeout=5, count=10)
        self.assertEqual([m["seq"] for _t, _ty, m in outs],
                         list(range(1, 11)), "audio order must be FIFO")

    def test_timing_fields_present(self):
        c = self.client()
        c.audio(1)
        outs = c.wait_for(proto.AUDIO_OUT, timeout=5)
        self.assertTrue(outs)
        meta = outs[0][2]
        self.assertEqual(meta["session_id"], c.ready["session_id"])
        timing = meta["timing"]
        for key in ("queue_wait_ms", "inference_ms", "engine_wall_ms",
                    "output_wait_ms"):
            self.assertIn(key, timing)
            self.assertGreaterEqual(timing[key], 0)
        self.assertIn("cloud_pipeline_v1", c.ready["capabilities"])


class TestOverloadBounded(Phase1ServerCase):
    engine_delay = 0.08
    queue_blocks = 4

    def test_input_queue_drops_oldest_and_reports(self):
        c = self.client()
        for seq in range(1, 21):
            c.audio(seq)
            time.sleep(0.01)
        # Drain whatever survives.
        deadline = time.perf_counter() + 5
        last, stable = -1, time.perf_counter()
        while time.perf_counter() < deadline:
            count = len(c.audio_outs())
            if count != last:
                last, stable = count, time.perf_counter()
            elif time.perf_counter() - stable > 0.5:
                break
            time.sleep(0.01)
        seqs = [m["seq"] for _t, m in c.audio_outs()]
        self.assertEqual(seqs, sorted(seqs), "survivors stay ordered")
        self.assertLess(len(seqs), 20, "stale blocks must be dropped")
        self.assertEqual(seqs[-1], 20, "freshest block must survive")
        c.send(proto.CONFIG, {"config": {}})
        stats = c.wait_for(proto.STATS, timeout=5)
        self.assertTrue(stats)
        pipeline = stats[-1][2]["pipeline"]
        self.assertGreater(pipeline["dropped_input_blocks"], 0)
        self.assertGreater(pipeline["overload_events"], 0)
        self.assertEqual(pipeline["received_blocks"], 20)
        self.assertLessEqual(pipeline["input_queue"]["peak_depth"], 5)


class TestInferenceErrorSurvives(Phase1ServerCase):
    def test_error_block_does_not_kill_worker(self):
        self.engine.fail_seqs = {2}
        c = self.client()
        for seq in (1, 2, 3):
            c.audio(seq)
        outs = c.wait_for(proto.AUDIO_OUT, timeout=5, count=2)
        self.assertEqual([m["seq"] for _t, _ty, m in outs], [1, 3])
        errors = c.wait_for(proto.ERROR, timeout=5)
        self.assertTrue(errors)
        self.assertEqual(errors[0][2]["code"], "engine_error")


class TestSessionIsolation(Phase1ServerCase):
    engine_delay = 0.05

    def test_new_session_supersedes_old(self):
        old = self.client()
        for seq in range(1, 9):
            old.audio(seq)
        new = self.client()
        self.assertGreater(new.ready["session_id"],
                           old.ready["session_id"])
        new.audio(101)
        outs = new.wait_for(proto.AUDIO_OUT, timeout=5)
        self.assertTrue(outs)
        self.assertEqual(outs[0][2]["seq"], 101)
        self.assertEqual(outs[0][2]["session_id"],
                         new.ready["session_id"])
        # Old session's queued blocks must not be processed into the
        # new session; at most the one already in flight may finish.
        time.sleep(0.4)
        self.assertLessEqual(
            len([s for s in self.engine.calls if s < 100]), 2)
        self.assertGreaterEqual(self.engine.resets, 2)

    def test_seq_gap_and_duplicate_counted(self):
        c = self.client()
        for seq in (1, 2, 2, 5):
            c.audio(seq)
        c.wait_for(proto.AUDIO_OUT, timeout=5, count=4)
        c.send(proto.CONFIG, {"config": {}})
        stats = c.wait_for(proto.STATS, timeout=5)
        pipeline = stats[-1][2]["pipeline"]
        self.assertEqual(pipeline["seq_duplicates"], 1)
        self.assertEqual(pipeline["seq_gap_blocks"], 2)  # 3,4 missing


class TestQueueUnits(unittest.TestCase):
    def test_job_queue_never_drops_control(self):
        q = _JobQueue(2)
        q.put_audio({"kind": "audio", "duration_ms": 260})
        q.put_control({"kind": "control", "fn": lambda: None})
        q.put_audio({"kind": "audio", "duration_ms": 260})
        dropped = q.put_audio({"kind": "audio", "duration_ms": 260})
        self.assertEqual(len(dropped), 1)
        kinds = [q.get(0.01)["kind"] for _ in range(3)]
        self.assertEqual(kinds, ["control", "audio", "audio"])
        snap = q.snapshot()
        self.assertEqual(snap["dropped"], 1)

    def test_out_queue_control_priority_and_audio_bound(self):
        q = _OutQueue(2)
        for seq in (1, 2, 3):
            q.put_audio({"kind": "audio", "duration_ms": 260,
                         "meta": {"seq": seq}})
        q.put_control({"kind": "control", "meta": {}})
        self.assertEqual(q.get(0.01)["kind"], "control")
        self.assertEqual(q.get(0.01)["meta"]["seq"], 2)  # 1 dropped
        self.assertEqual(q.get(0.01)["meta"]["seq"], 3)
        self.assertEqual(q.snapshot()["dropped"], 1)

    def test_percentile(self):
        self.assertIsNone(_percentile([], 95))
        self.assertEqual(_percentile([10, 20, 30], 50), 20)


if __name__ == "__main__":
    unittest.main()

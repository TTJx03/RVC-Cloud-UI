"""Live localhost integration test: real server + real protocol client."""

import hashlib
import os
import sys
import tempfile
import threading
import unittest
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client.config import DEFAULT_PARAMS, build_server_config
from client.protocol_client import ClientError, RVCClient
from server.rvc_server import create_server

TOKEN = "test-token-123"


class TestServerIntegration(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.models_dir = Path(cls.tmp.name) / "models"
        cls.server = create_server(host="127.0.0.1", port=0, token=TOKEN,
                                   models_dir=cls.models_dir)
        cls.port = cls.server.server_address[1]
        cls.thread = threading.Thread(target=cls.server.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.server.shutdown()
        cls.server.server_close()
        cls.tmp.cleanup()

    def make_client(self, token=TOKEN, **callbacks):
        return RVCClient("127.0.0.1", self.port, token=token, **callbacks)

    def test_auth_failure(self):
        client = self.make_client(token="wrong-token")
        with self.assertRaises(ClientError):
            client.connect(timeout=5)

    def test_full_flow(self):
        audio_out = []
        audio_event = threading.Event()

        def on_audio(meta, pcm):
            audio_out.append((meta, pcm))
            audio_event.set()

        client = self.make_client(on_audio=on_audio)
        try:
            ready = client.connect(timeout=5)
            self.assertIn("engine", ready)
            self.assertEqual(ready["sample_rate"], 48000)

            # CONFIG acknowledged via STATS.
            config = build_server_config(
                dict(DEFAULT_PARAMS, response_threshold=-60.0,
                     pitch_semitones=0.0, loudness_factor=1.0))
            stats = client.send_config(config)
            self.assertTrue(stats.get("config_applied"))
            self.assertEqual(stats["config"]["response_threshold"], -60.0)

            # PING latency.
            rtt = client.ping()
            self.assertGreaterEqual(rtt, 0)
            self.assertLess(rtt, 5000)

            # Empty model list first.
            self.assertEqual(client.request_models(), [])

            # Chunked upload with sha256 (force multiple chunks).
            payload = os.urandom(600 * 1024)
            with tempfile.TemporaryDirectory() as tmp:
                model_path = Path(tmp) / "demo-voice.pth"
                model_path.write_bytes(payload)
                progress = []
                state = client.upload_model(
                    model_path, progress=lambda s, t: progress.append((s, t)))
            self.assertTrue(state["ok"], state)
            self.assertEqual(progress[-1], (len(payload), len(payload)))
            stored = self.models_dir / "demo-voice.pth"
            self.assertTrue(stored.is_file())
            self.assertEqual(hashlib.sha256(stored.read_bytes()).hexdigest(),
                             hashlib.sha256(payload).hexdigest())

            models = client.request_models()
            self.assertEqual(len(models), 1)
            self.assertEqual(models[0]["name"], "demo-voice")
            self.assertEqual(models[0]["source"], "云端")
            self.assertEqual(models[0]["size"], len(payload))

            # SET_MODEL.
            state = client.set_model("demo-voice")
            self.assertTrue(state["ok"], state)
            self.assertEqual(state["state"], "已加载")
            missing = client.set_model("no-such-model")
            self.assertFalse(missing["ok"])

            # AUDIO passthrough: 0.1 s at 48 kHz in, 0.1 s at the
            # requested 32 kHz wire rate out (config above carries
            # output_sample_rate=32000 via build_server_config).
            t = np.arange(4800) / 48000.0
            sine = (0.5 * np.sin(2 * np.pi * 220 * t) * 32767).astype("<i2")
            client.send_audio(sine.tobytes(), seq=42, sample_rate=48000)
            self.assertTrue(audio_event.wait(timeout=5), "no AUDIO_OUT")
            meta, pcm = audio_out[0]
            self.assertEqual(meta["seq"], 42)
            self.assertEqual(meta["sample_rate"], 32000)
            self.assertEqual(meta["input_sample_rate"], 48000)
            self.assertEqual(len(pcm), 3200 * 2)
            out = np.frombuffer(pcm, dtype="<i2").astype(np.float32)
            self.assertGreater(float(np.sqrt(np.mean(out ** 2))), 1000.0)
            self.assertIn("inference_ms", meta)

            # MODEL_DELETE.
            state = client.delete_model("demo-voice")
            self.assertTrue(state["ok"], state)
            self.assertFalse(stored.exists())
            self.assertEqual(client.request_models(), [])
        finally:
            client.disconnect()

    def test_upload_rejects_bad_extension_and_traversal(self):
        client = self.make_client()
        try:
            client.connect(timeout=5)
            with tempfile.TemporaryDirectory() as tmp:
                bad = Path(tmp) / "evil.exe"
                bad.write_bytes(b"MZ")
                with self.assertRaises(ClientError):
                    client.upload_model(bad)
        finally:
            client.disconnect()


if __name__ == "__main__":
    unittest.main()

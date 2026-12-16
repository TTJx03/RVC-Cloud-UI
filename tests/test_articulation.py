"""咬字算法: pad pinning, config persistence, upload path, record helpers."""
import json
import sys
import tempfile
import types
import unittest
import wave
from pathlib import Path

import numpy as np

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client import cloud as cloud_mod
from client.app import (open_record_stream, pcm16_peak_dbfs,
                        record_stream_candidates,
                        streaming_input_blocksize, write_wav_pcm16)
from client.config import build_server_config, load_config, save_config
from server.rvc_engine_adapter import (
    RVCPackageEngine, apply_articulation_pad, articulation_resident_samples,
    prepare_articulation_pad)


class TestPadPrepare(unittest.TestCase):
    def test_tile_trim_normalize(self):
        wave16 = np.full(16000, 0.5, dtype=np.float32)  # 1 s
        pad = prepare_articulation_pad(wave16, 22400)   # 1.4 s context
        self.assertEqual(pad.size, 22400)
        self.assertAlmostEqual(float(np.max(np.abs(pad))), 0.35, places=5)

    def test_keeps_last_context_samples(self):
        wave16 = np.arange(48000, dtype=np.float32) / 48000.0
        pad = prepare_articulation_pad(wave16, 16000)
        # Last 1 s kept, then peak-normalised to 0.35.
        self.assertAlmostEqual(float(pad[-1]), 0.35, places=4)
        self.assertGreater(float(pad[0]), 0.2)

    def test_zero_context_and_short_pad_rejected(self):
        with self.assertRaises(ValueError):
            prepare_articulation_pad(np.ones(16000, np.float32), 0)
        with self.assertRaises(ValueError):
            prepare_articulation_pad(np.ones(80, np.float32), 16000)


class TestPadPinning(unittest.TestCase):
    def test_initial_fills_context_resident_pins_first_half(self):
        context = 22400
        pad = prepare_articulation_pad(
            np.linspace(-1, 1, 80000, dtype=np.float32), context)
        window = np.zeros(context + 4160, dtype=np.float32)
        initial = apply_articulation_pad(window, pad, context,
                                         initial=True)
        np.testing.assert_allclose(initial[:context], pad)
        self.assertTrue(np.all(initial[context:] == 0))
        resident = articulation_resident_samples(context)
        self.assertEqual(resident, 11200)
        live = np.full(context + 4160, 0.9, dtype=np.float32)
        pinned = apply_articulation_pad(live, pad, context, initial=False)
        np.testing.assert_allclose(pinned[:resident], pad[:resident])
        # Second half of context + block keep live mic audio.
        self.assertTrue(np.all(pinned[resident:] == np.float32(0.9)))
        # Original window untouched (rolling buffer safety).
        self.assertTrue(np.all(live == np.float32(0.9)))


class _FakeTensor:
    def __init__(self, arr):
        self.arr = arr

    def to(self, _device):
        return self


def _engine_with_fake_pipeline(package_root):
    engine = RVCPackageEngine.__new__(RVCPackageEngine)
    engine.package_root = str(package_root)
    engine._buffer_16k = np.zeros(0, dtype=np.float32)
    engine._sola_buffer = None
    engine._sola_key = None
    engine.index_path = None
    engine._articulation_enabled = False
    engine._articulation_active = False
    engine._articulation_reason = ""
    engine._articulation_pad = None
    engine._articulation_pad_key = None
    engine._articulation_primed = False
    engine._articulation_logged_key = None
    seen = []

    class _Pipeline:
        tgt_sr = 16000
        device = "cpu"
        f0_up_key = 0
        formant_shift = 0.0
        index_rate = 0.0

        def infer(self, wav, _block, _skip, return_length, _method):
            seen.append(np.array(wav.arr, copy=True))
            return np.zeros(return_length * 160, dtype=np.float32)

    engine._pipeline = _Pipeline()
    return engine, seen


class TestAdapterArticulation(unittest.TestCase):
    def setUp(self):
        fake_torch = types.ModuleType("torch")
        fake_torch.from_numpy = lambda arr: _FakeTensor(arr)
        self._saved = sys.modules.get("torch")
        sys.modules["torch"] = fake_torch
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        pad_dir = self.root / "rvc_articulation"
        pad_dir.mkdir()
        # 5 s pad at 16 kHz, distinctive ramp.
        pcm = (np.linspace(-0.8, 0.8, 80000) * 32767).astype("<i2")
        write_wav_pcm16(pad_dir / "articulation_pad.wav",
                        pcm.tobytes(), 16000)
        self.pcm = (np.full(4160, 0.1) * 32767).astype("<i2").tobytes()
        self.config = {"crossfade": 0.05, "sola_search_window": 20,
                       "extra_inference_time": 1.4, "loudness_factor": 1.0,
                       "articulation_enabled": True}

    def tearDown(self):
        if self._saved is None:
            sys.modules.pop("torch", None)
        else:
            sys.modules["torch"] = self._saved
        self._tmp.cleanup()

    def test_pad_pinned_initial_then_resident(self):
        engine, seen = _engine_with_fake_pipeline(self.root)
        engine._infer_chunk(self.pcm, self.config, 16000, 16000)
        self.assertTrue(engine._articulation_active)
        context = 22400
        pad = engine._articulation_pad
        np.testing.assert_allclose(seen[0][:context], pad, atol=1e-6)
        engine._infer_chunk(self.pcm, self.config, 16000, 16000)
        resident = articulation_resident_samples(context)
        np.testing.assert_allclose(seen[1][:resident], pad[:resident],
                                   atol=1e-6)
        # Unpinned second half is live history, not the pad.
        self.assertFalse(np.allclose(seen[1][resident:context],
                                     pad[resident:context], atol=1e-3))

    def test_disabled_is_normal(self):
        engine, seen = _engine_with_fake_pipeline(self.root)
        cfg = dict(self.config, articulation_enabled=False)
        engine._infer_chunk(self.pcm, cfg, 16000, 16000)
        self.assertFalse(engine._articulation_active)
        self.assertTrue(np.all(seen[0][:1000] == 0))  # zero-pad history

    def test_missing_pad_never_fake_active(self):
        (self.root / "rvc_articulation" / "articulation_pad.wav").unlink()
        engine, _seen = _engine_with_fake_pipeline(self.root)
        engine._infer_chunk(self.pcm, self.config, 16000, 16000)
        self.assertTrue(engine._articulation_enabled)
        self.assertFalse(engine._articulation_active)
        self.assertIn("不存在", engine._articulation_reason)

    def test_zero_extra_not_active(self):
        engine, _seen = _engine_with_fake_pipeline(self.root)
        cfg = dict(self.config, extra_inference_time=0)
        engine._infer_chunk(self.pcm, cfg, 16000, 16000)
        self.assertFalse(engine._articulation_active)
        self.assertIn("额外推理时长为 0", engine._articulation_reason)


class TestConfigPersistence(unittest.TestCase):
    def test_switch_persisted_and_sent(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config({"articulation_enabled": True, "params": {}}, path)
            loaded = load_config(path)
            self.assertTrue(loaded["articulation_enabled"])
            raw = json.loads(path.read_text(encoding="utf-8"))
            self.assertTrue(raw["articulation_enabled"])
        cfg = build_server_config({}, articulation_enabled=True)
        self.assertTrue(cfg["articulation_enabled"])
        self.assertFalse(build_server_config({})["articulation_enabled"])
        # Default off for old configs without the key.
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text("{}", encoding="utf-8")
            self.assertFalse(load_config(path)["articulation_enabled"])


class TestUploadPath(unittest.TestCase):
    def test_remote_path(self):
        self.assertEqual(
            cloud_mod.articulation_remote_path(
                "/root/autodl-tmp/rvc-cloud/rvc-package/RVC20260718NvidiaEA"),
            "/root/autodl-tmp/rvc-cloud/rvc-package/"
            "RVC20260718NvidiaEA/rvc_articulation/articulation_pad.wav")
        with self.assertRaises(cloud_mod.CloudError):
            cloud_mod.articulation_remote_path("../relative")

    def test_parse_package_json_root(self):
        self.assertEqual(
            cloud_mod.parse_rvc_root_from_package_json(
                '{"rvc_root": "/a/b/RVC/", "gpu_type": "x"}'), "/a/b/RVC")
        self.assertIsNone(cloud_mod.parse_rvc_root_from_package_json("{}"))
        self.assertIsNone(cloud_mod.parse_rvc_root_from_package_json("junk"))
        self.assertIsNone(cloud_mod.parse_rvc_root_from_package_json(
            '{"rvc_root": "relative/path"}'))


class TestRecordHelpers(unittest.TestCase):
    def test_peak_dbfs(self):
        loud = (np.full(1000, 16384, dtype=np.int32)).astype("<i2").tobytes()
        self.assertAlmostEqual(pcm16_peak_dbfs(loud), -6.02, places=1)
        self.assertEqual(pcm16_peak_dbfs(b"\x00\x00" * 100), -120.0)
        quiet = (np.full(1000, 100, dtype=np.int32)).astype("<i2").tobytes()
        self.assertLess(pcm16_peak_dbfs(quiet), -40.0)

    def test_write_wav_roundtrip(self):
        pcm = (np.sin(np.arange(8000) / 10.0) * 10000).astype("<i2").tobytes()
        with tempfile.TemporaryDirectory() as tmp:
            path = write_wav_pcm16(Path(tmp) / "sub" / "pad.wav", pcm, 16000)
            with wave.open(str(path), "rb") as wav:
                self.assertEqual(wav.getnchannels(), 1)
                self.assertEqual(wav.getframerate(), 16000)
                self.assertEqual(wav.readframes(8000), pcm)


class TestRecordFallback(unittest.TestCase):
    MIC = {"index": 97, "name": "Mix 03 (ASIOVADPRO Driver)",
           "hostapi": "Windows WASAPI", "default_samplerate": 44100,
           "label": "[97] Mix 03 (ASIOVADPRO Driver) (Windows WASAPI)"}
    DEVICES = [MIC,
               {"index": 4, "name": "Mix 03 (ASIOVADPRO Driver)",
                "hostapi": "MME", "default_samplerate": 44100,
                "label": "[4] Mix 03 (ASIOVADPRO Driver) (MME)"},
               {"index": 1, "name": "Default Mic", "hostapi": "MME",
                "default_samplerate": 48000, "label": "[1] Default Mic (MME)"}]

    def test_candidate_chain_order_and_blocksize(self):
        cands = record_stream_candidates(self.MIC, self.DEVICES, 0.26,
                                         default_index=1)
        self.assertEqual([(c["index"], c["samplerate"]) for c in cands],
                         [(97, 44100), (97, 48000), (4, 44100), (1, 48000)])
        # Same large block as streaming, never 1024.
        self.assertEqual(cands[0]["blocksize"],
                         streaming_input_blocksize(44100, 0.26))
        self.assertGreater(cands[0]["blocksize"], 1024)

    def test_dedup_when_default_is_selected(self):
        cands = record_stream_candidates(self.MIC, self.DEVICES, 0.26,
                                         default_index=97)
        self.assertEqual([c["index"] for c in cands], [97, 97, 4])

    def test_open_falls_back_and_logs_errors(self):
        calls = []

        class FakeStream:
            def __init__(self, **kw):
                calls.append(kw)
                if kw["device"] == 97:
                    raise RuntimeError("PaErrorCode -9999 WdmSyncIoctl")
            def start(self):
                pass
            def close(self):
                pass

        fake_sd = types.SimpleNamespace(RawInputStream=FakeStream)
        cands = record_stream_candidates(self.MIC, self.DEVICES, 0.26,
                                         default_index=1)
        stream, used, errors = open_record_stream(fake_sd, cands,
                                                  lambda *a: None)
        self.assertEqual(used["index"], 4)  # same-name MME
        self.assertEqual(len(errors), 2)
        self.assertIn("-9999", errors[0])
        # Params mirror streaming input stream.
        self.assertEqual(calls[-1]["channels"], 1)
        self.assertEqual(calls[-1]["dtype"], "int16")
        self.assertEqual(calls[-1]["blocksize"],
                         streaming_input_blocksize(44100, 0.26))
        self.assertIsNone(calls[-1]["extra_settings"])

    def test_open_all_fail_raises_with_all_errors(self):
        class FakeStream:
            def __init__(self, **kw):
                raise RuntimeError("nope")
        fake_sd = types.SimpleNamespace(RawInputStream=FakeStream)
        cands = record_stream_candidates(self.MIC, self.DEVICES, 0.26)
        with self.assertRaises(RuntimeError) as ctx:
            open_record_stream(fake_sd, cands, lambda *a: None)
        self.assertIn("所有录制设备尝试均失败", str(ctx.exception))


if __name__ == "__main__":
    unittest.main()

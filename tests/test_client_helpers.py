import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client.config import (
    DEFAULT_PARAMS, PARAM_DEFS, PRESETS, apply_preset, build_server_config,
    clamp_params, load_config, preset_for_latency, save_config,
)
from client.ssh_parse import parse_ssh_command
from server.rvc_server import safe_model_filename


class TestSSHParse(unittest.TestCase):
    def test_autodl_style(self):
        parsed = parse_ssh_command("ssh -p 12345 root@connect.nmb1.seetacloud.com")
        self.assertEqual(parsed["host"], "connect.nmb1.seetacloud.com")
        self.assertEqual(parsed["port"], 12345)
        self.assertEqual(parsed["user"], "root")
        self.assertIsNone(parsed["key_path"])

    def test_trailing_port_and_key(self):
        parsed = parse_ssh_command("ssh -i ~/.ssh/id_rsa user@1.2.3.4 -p 2222")
        self.assertEqual(
            (parsed["host"], parsed["port"], parsed["user"], parsed["key_path"]),
            ("1.2.3.4", 2222, "user", "~/.ssh/id_rsa"))

    def test_attached_values_and_login_name(self):
        parsed = parse_ssh_command("ssh -l root -p22 host.example.com")
        self.assertEqual((parsed["host"], parsed["port"], parsed["user"]),
                         ("host.example.com", 22, "root"))

    def test_options_with_values_are_skipped(self):
        parsed = parse_ssh_command(
            "ssh -o StrictHostKeyChecking=no -J jump@bastion -N root@10.0.0.1")
        self.assertEqual((parsed["host"], parsed["user"]), ("10.0.0.1", "root"))

    def test_ssh_url(self):
        parsed = parse_ssh_command("ssh://root@host.example.com:2200")
        self.assertEqual((parsed["host"], parsed["port"], parsed["user"]),
                         ("host.example.com", 2200, "root"))

    def test_invalid(self):
        with self.assertRaises(ValueError):
            parse_ssh_command("")
        with self.assertRaises(ValueError):
            parse_ssh_command("ssh -p notaport root@host")


class TestPresetsAndParams(unittest.TestCase):
    def test_all_spec_params_exist(self):
        keys = {d["key"] for d in PARAM_DEFS}
        for key in ("response_threshold", "pitch_semitones", "gender_factor",
                    "index_rate", "loudness_factor", "sample_length",
                    "fade_in_out", "extra_inference_time", "local_output_volume",
                    "filter_radius", "protect", "sid",
                    "extra_frame", "crossfade", "sola_search_window"):
            self.assertIn(key, keys)

    def test_preset_extra_context_generous_everywhere(self):
        # Extra context drives clarity at ~no latency cost, so no
        # preset may starve it (本地同款 1.4 s is the reference).
        expected = {"极低延迟": 0.5, "低延迟": 0.8, "平衡": 1.0,
                    "本地同款": 1.4, "抗抖动": 1.4, "音质优先": 1.5}
        for name, extra in expected.items():
            self.assertEqual(
                PRESETS[name]["extra_inference_time"], extra, name)

    def test_presets_apply_and_keep_voice_params(self):
        params = dict(DEFAULT_PARAMS, pitch_semitones=12.0, index_rate=0.5)
        for name, values in PRESETS.items():
            applied = apply_preset(params, name)
            for key, value in values.items():
                self.assertEqual(applied[key], clamp_params({key: value})[key],
                                 f"{name}:{key}")
            self.assertEqual(applied["pitch_semitones"], 12)
            self.assertEqual(applied["index_rate"], 0.5)

    def test_auto_tune_by_latency(self):
        self.assertEqual(preset_for_latency(None), "平衡")
        self.assertEqual(preset_for_latency(10), "极低延迟")
        self.assertEqual(preset_for_latency(50), "低延迟")
        self.assertEqual(preset_for_latency(100), "平衡")
        self.assertEqual(preset_for_latency(300), "抗抖动")
        applied = apply_preset(dict(DEFAULT_PARAMS), "自动调优", rtt_ms=10)
        self.assertEqual(applied["sample_length"],
                         PRESETS["极低延迟"]["sample_length"])
        # Small-block presets keep a wide SOLA crossfade/search:
        # narrow values sounded effect-like live (2026-12-17).
        for name in ("极低延迟", "低延迟"):
            self.assertGreaterEqual(PRESETS[name]["crossfade"], 0.05)
            self.assertGreaterEqual(PRESETS[name]["sola_search_window"], 20.0)

    def test_clamp_and_f0(self):
        clamped = clamp_params({"pitch_semitones": 999, "index_rate": -1,
                                "f0_method": "bogus", "sid": 2.6})
        self.assertEqual(clamped["pitch_semitones"], 24)
        self.assertEqual(clamped["index_rate"], 0.0)
        self.assertEqual(clamped["f0_method"], "rmvpe")
        self.assertEqual(clamped["sid"], 3)

    def test_server_config_has_extensions_hook(self):
        config = build_server_config(dict(DEFAULT_PARAMS), extensions={})
        self.assertEqual(config["extensions"], {})
        self.assertIn("filter_radius", config)


class TestConfigPersistence(unittest.TestCase):
    def test_save_load_roundtrip_strips_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config({
                "server_host": "10.0.0.2", "server_port": 9000,
                "server_token": "SECRET1", "cloud_password": "SECRET2",
                "autodl_token": "SECRET3", "password": "SECRET4",
                "cloud_key_path": "~/.ssh/id_rsa",
                "params": dict(DEFAULT_PARAMS, pitch_semitones=5),
            }, path)
            raw = path.read_text(encoding="utf-8")
            for secret in ("SECRET1", "SECRET2", "SECRET3", "SECRET4"):
                self.assertNotIn(secret, raw)
            loaded = load_config(path)
            self.assertEqual(loaded["server_host"], "10.0.0.2")
            self.assertEqual(loaded["server_port"], 9000)
            self.assertEqual(loaded["cloud_key_path"], "~/.ssh/id_rsa")
            self.assertEqual(loaded["params"]["pitch_semitones"], 5)
            self.assertNotIn("server_token", loaded)

    def test_load_missing_file_gives_defaults(self):
        with tempfile.TemporaryDirectory() as tmp:
            loaded = load_config(Path(tmp) / "nope.json")
            self.assertEqual(loaded["cloud_install_dir"],
                             "/root/autodl-tmp/rvc-cloud")
            self.assertIn("params", loaded)

    def test_load_ignores_planted_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            path.write_text(json.dumps({"token": "x", "server_host": "h"}),
                            encoding="utf-8")
            loaded = load_config(path)
            self.assertNotIn("token", loaded)
            self.assertEqual(loaded["server_host"], "h")


class TestSafeFilename(unittest.TestCase):
    def test_accepts_model_files(self):
        self.assertEqual(safe_model_filename("voice.pth"), "voice.pth")
        self.assertEqual(safe_model_filename("模型.index"), "模型.index")

    def test_rejects_traversal_and_others(self):
        for bad in ("../evil.pth", "/etc/passwd.pth", "a/b.pth", "x.exe",
                    ".hidden.pth", "", "..", "noext"):
            self.assertIsNone(safe_model_filename(bad), bad)


if __name__ == "__main__":
    unittest.main()

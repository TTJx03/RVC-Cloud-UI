import json
import socket
import sys
import threading
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client.ui_bridge import (  # noqa: E402
    PROTOCOL_VERSION, CoreBridgeHandler, UiBridgeServer,
)


SAVED = {}


def fake_config():
    cfg = {
        "mode": "local",
        "server_host": "127.0.0.1",
        "server_port": 8765,
        "mic_device": "麦克风 (WASAPI)",
        "output_device": "扬声器 (WASAPI)",
        "server_token": "should-never-leak",
        "cloud_password": "should-never-leak",
        "params": {"pitch_semitones": 3, "f0_method": "fcpe",
                   "precision_mode": "fp16"},
    }
    cfg.update(SAVED)
    return cfg


def fake_save(cfg):
    SAVED.clear()
    SAVED.update(cfg)
    return Path("/tmp/fake-config.json")


class BridgeClient:
    def __init__(self, port):
        self.sock = socket.create_connection(("127.0.0.1", port), timeout=5)
        self.file = self.sock.makefile("rb")

    def call(self, req_id, method, params=None):
        line = json.dumps({"id": req_id, "method": method,
                           "params": params or {}}) + "\n"
        self.sock.sendall(line.encode("utf-8"))
        return self.read()

    def read(self):
        line = self.file.readline()
        assert line, "bridge closed the connection unexpectedly"
        return json.loads(line.decode("utf-8"))

    def close(self):
        self.file.close()
        self.sock.close()


class TestUiBridge(unittest.TestCase):
    def start_server(self, token=""):
        SAVED.clear()
        handler = CoreBridgeHandler(config_loader=fake_config,
                                    config_saver=fake_save)
        self.handler = handler
        server = UiBridgeServer(("127.0.0.1", 0), handler=handler,
                                token=token)
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        self.addCleanup(server.shutdown)
        self.addCleanup(server.server_close)
        return server.server_address[1]

    def hello(self, client, token=""):
        reply = client.call(1, "hello", {
            "protocol": PROTOCOL_VERSION, "client": "PanelUI",
            "token": token})
        self.assertTrue(reply["ok"], reply)
        event = client.read()
        self.assertEqual(event["event"], "state")
        return event["data"]

    def test_hello_ping_get_state_roundtrip(self):
        client = BridgeClient(self.start_server())
        self.addCleanup(client.close)

        state = self.hello(client)
        self.assertEqual(state["mode"], "local")
        self.assertEqual(state["params"]["pitch_semitones"], 3)
        self.assertIn("本地模式", state["summary"])
        self.assertTrue(state["param_defs"])

        pong = client.call(2, "ping")
        self.assertTrue(pong["result"]["pong"])

        again = client.call(3, "get_state")
        self.assertEqual(again["id"], 3)
        self.assertEqual(again["result"]["mic_device"], "麦克风 (WASAPI)")

    def test_ping_carries_fields_ui_reads_unconditionally(self):
        # 界面每 5 秒 ping 一次；ping 响应必须带上 ESP32 IP、预设、
        # 干声状态和主机密钥弹窗，否则旧版界面会把它们清空
        # （IP 闪烁、预设高亮消失、确认弹窗被清掉）。
        client = BridgeClient(self.start_server())
        self.addCleanup(client.close)
        self.hello(client)
        self.handler.backend.state["esp32_ip"] = "192.168.1.50"
        self.handler.last_preset = "preset-a"
        self.handler.articulation_status = "云端干声: 已检测"
        self.handler._host_key_prompt = {
            "hostname": "example.com", "key_name": "ssh-ed25519",
            "fingerprint": "SHA256:abc"}
        pong = client.call(2, "ping")["result"]
        self.assertEqual(pong["esp32_ip"], "192.168.1.50")
        self.assertEqual(pong["last_preset"], "preset-a")
        self.assertEqual(pong["articulation_status"], "云端干声: 已检测")
        self.assertEqual(pong["host_key_prompt"]["hostname"],
                         "example.com")

    def test_state_never_contains_secrets(self):
        client = BridgeClient(self.start_server())
        self.addCleanup(client.close)
        state = self.hello(client)
        blob = json.dumps(state, ensure_ascii=False)
        self.assertNotIn("should-never-leak", blob)
        self.assertNotIn("server_token", blob)
        self.assertNotIn("cloud_password", blob)

    def test_hello_required_and_unknown_method(self):
        client = BridgeClient(self.start_server())
        self.addCleanup(client.close)

        early = client.call(1, "ping")
        self.assertFalse(early["ok"])
        self.assertEqual(early["error"]["code"], "hello_required")

        self.hello(client)
        unknown = client.call(2, "no_such_method")
        self.assertFalse(unknown["ok"])
        self.assertEqual(unknown["error"]["code"], "unknown_method")

    def test_bad_json_and_protocol_mismatch(self):
        client = BridgeClient(self.start_server())
        self.addCleanup(client.close)

        client.sock.sendall(b"this is not json\n")
        reply = client.read()
        self.assertEqual(reply["error"]["code"], "bad_json")

        reply = client.call(1, "hello", {"protocol": 999})
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["code"], "unsupported_protocol")

    def test_token_required_when_configured(self):
        port = self.start_server(token="s3cret-token")

        bad = BridgeClient(port)
        reply = bad.call(1, "hello", {
            "protocol": PROTOCOL_VERSION, "token": "wrong"})
        self.assertFalse(reply["ok"])
        self.assertEqual(reply["error"]["code"], "unauthorized")
        bad.close()

        good = BridgeClient(port)
        self.addCleanup(good.close)
        state = self.hello(good, token="s3cret-token")
        self.assertEqual(state["mode"], "local")

    def test_set_mode_and_select_model_persist(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            models = Path(tmp)
            (models / "guanguanV1.pth").write_bytes(b"x" * 2048)
            (models / "guanguanV1.index").write_bytes(b"y" * 512)
            (models / "other.pth").write_bytes(b"z")
            SAVED["local_models_dir"] = str(models)

            client = BridgeClient(self.start_server())
            self.addCleanup(client.close)
            # start_server cleared SAVED; restore the models dir.
            SAVED["local_models_dir"] = str(models)
            state = self.hello(client)
            names = [m["name"] for m in state["models"]]
            self.assertEqual(names, ["guanguanV1", "other"])
            self.assertEqual(state["models"][0]["size"], 2560)
            self.assertIsNone(state["current_model"])

            reply = client.call(2, "set_mode", {"mode": "cloud"})
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(reply["result"]["mode"], "cloud")
            self.assertEqual(SAVED["mode"], "cloud")

            reply = client.call(3, "set_mode", {"mode": "mars"})
            self.assertFalse(reply["ok"])
            self.assertEqual(reply["error"]["code"], "bad_params")

            reply = client.call(4, "select_model",
                                {"name": "guanguanV1"})
            self.assertTrue(reply["ok"], reply)
            self.assertEqual(reply["result"]["current_model"],
                             "guanguanV1")
            self.assertEqual(SAVED["current_model"], "guanguanV1")

            reply = client.call(5, "select_model", {"name": "nope"})
            self.assertFalse(reply["ok"])
            self.assertEqual(reply["error"]["code"], "model_not_found")

    def test_models_dir_next_to_exe_and_auto_created(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            # 配置里是旧默认 ~/RVCCloudModels，应被忽略，
            # 改用 hello 里报的 exe 目录，并自动创建文件夹。
            SAVED["local_models_dir"] = str(
                Path.home() / "RVCCloudModels")
            client = BridgeClient(self.start_server())
            self.addCleanup(client.close)
            SAVED["local_models_dir"] = str(
                Path.home() / "RVCCloudModels")
            reply = client.call(1, "hello", {
                "protocol": PROTOCOL_VERSION, "client": "PanelUI",
                "exe_dir": tmp})
            self.assertTrue(reply["ok"], reply)
            state = client.read()["data"]
            expected = Path(tmp) / "RVCCloudModels"
            self.assertEqual(state["local_models_dir"], str(expected))
            self.assertTrue(expected.is_dir())

    def test_set_device_and_param_persist(self):
        client = BridgeClient(self.start_server())
        self.addCleanup(client.close)
        self.hello(client)
        reply = client.call(2, "set_device",
                            {"kind": "mic", "label": "USB 麦克风"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(SAVED["mic_device"], "USB 麦克风")
        reply = client.call(3, "set_param",
                            {"key": "pitch_semitones", "value": 5})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(SAVED["params"]["pitch_semitones"], 5)
        reply = client.call(4, "set_device",
                            {"kind": "mars", "label": "x"})
        self.assertFalse(reply["ok"])
        # Bridge device (Mix input channels) is stored separately and
        # must not overwrite the cloud output device.
        reply = client.call(5, "set_device",
                            {"kind": "bridge",
                             "label": "[97] Mix 03 (Windows WASAPI)"})
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(SAVED["bridge_device"],
                         "[97] Mix 03 (Windows WASAPI)")
        self.assertEqual(SAVED["output_device"], "扬声器 (WASAPI)")

    def test_start_streaming_failure_surfaces_in_status(self):
        import time
        client = BridgeClient(self.start_server())
        self.addCleanup(client.close)
        self.hello(client)
        reply = client.call(2, "start_streaming")
        self.assertTrue(reply["ok"], reply)
        self.assertEqual(reply["result"]["busy"], "开始变声")
        # Async failure (nothing listening on 8765) is pushed as state.
        deadline = time.time() + 10
        status = ""
        while time.time() < deadline:
            event = client.read()
            if event.get("event") == "state":
                status = event["data"]["status_text"]
                if not event["data"]["busy"]:
                    break
        self.assertIn("失败", status)

    def test_non_loopback_bind_rejected(self):
        with self.assertRaises(ValueError):
            UiBridgeServer(("0.0.0.0", 0),
                           handler=CoreBridgeHandler(
                               config_loader=fake_config))


if __name__ == "__main__":
    unittest.main()

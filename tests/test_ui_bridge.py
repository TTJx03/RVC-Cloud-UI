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


def fake_config():
    return {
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
        handler = CoreBridgeHandler(config_loader=fake_config)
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

    def test_non_loopback_bind_rejected(self):
        with self.assertRaises(ValueError):
            UiBridgeServer(("0.0.0.0", 0),
                           handler=CoreBridgeHandler(
                               config_loader=fake_config))


if __name__ == "__main__":
    unittest.main()

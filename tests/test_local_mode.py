import socket
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client.local_mode import LocalServer, detect_python, validate_rvc_root


def _free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class TestLocalMode(unittest.TestCase):
    def _fake_root(self, tmp):
        root = Path(tmp)
        (root / "infer").mkdir()
        (root / "configs").mkdir()
        (root / "infer" / "rtrvc.py").write_text("")
        (root / "configs" / "config.py").write_text("")
        return root

    def test_validate_and_detect(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._fake_root(tmp)
            self.assertEqual(validate_rvc_root(root), [])
            self.assertEqual(detect_python(root), "")
            (root / "runtime").mkdir()
            (root / "runtime" / "python.exe").write_text("")
            self.assertTrue(detect_python(root).endswith("python.exe"))
            self.assertEqual(validate_rvc_root(Path(tmp) / "nope"),
                             ["infer/rtrvc.py", "configs/config.py"])

    def test_start_waits_for_listen_and_stop(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._fake_root(tmp)
            srv = LocalServer()
            srv.port = _free_port()
            try:
                message = srv.start(str(root), sys.executable)
                self.assertIn("已启动", message)
                self.assertTrue(srv.running)
                with socket.create_connection(
                        ("127.0.0.1", srv.port), timeout=2):
                    pass
            finally:
                srv.stop()
            self.assertFalse(srv.running)

    def test_phone_status_callback_runs_on_gui_thread(self):
        # Regression: QTimer.singleShot without a context object,
        # called from the netstat worker thread (no Qt event loop),
        # never fires, so the phone card would stay 未连接 forever.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        self.assertIn("_QT.singleShot(0, self,", window)
        self.assertNotIn("_QT.singleShot(0, lambda", window)

    def test_start_failure_is_loud_not_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._fake_root(tmp)
            srv = LocalServer()
            srv.port = _free_port()
            with self.assertRaises(RuntimeError):
                srv.start(str(root), "/bin/false")
            self.assertFalse(srv.running)


if __name__ == "__main__":
    unittest.main()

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

    def test_stop_local_clears_qr(self):
        # Regression (build-76): QR cleared on phone connect but not
        # on 停止本地服务, so a stale QR stayed on screen.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        stop = window.split("def _stop_local(self):", 1)[1].split(
            "def _update_mode_buttons", 1)[0]
        self.assertIn("self.qr_label.hide()", stop)
        self.assertIn('self.qr_label.setText("")', stop)

    def test_status_circle_transition_draws_inside_fixed_label(self):
        # Regression: animating b"size" on a setFixedSize(72, 72)
        # label inside a layout is clamped, and colour was repainted
        # instantly, so the promised 300ms transition never showed.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        self.assertNotIn('QPropertyAnimation(label, b"size"', window)
        self.assertIn("def _set_circle_color(self, label, color):", window)
        self.assertIn("QVariantAnimation", window)
        self.assertIn("scale_factor=0.88", window)

    def test_start_failure_is_loud_not_running(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = self._fake_root(tmp)
            srv = LocalServer()
            srv.port = _free_port()
            with self.assertRaises(RuntimeError):
                srv.start(str(root), "/bin/false")
            self.assertFalse(srv.running)

    def test_local_mode_wording_and_model_gate(self):
        # Regression (build-81 audit): shared console/params pages
        # kept cloud wording in local mode (badge 未上传, 刷新云端模型,
        # sidebar 云端/SSH 隧道, FX 云端执行), and selecting a local
        # model before starting the local service copied on the UI
        # thread then dialled whatever host/token was left over.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        self.assertIn("本地文件 · 直接使用", window)
        self.assertIn("刷新本地服务模型", window)
        self.assertIn("本地服务执行", window)
        local_use = window.split(
            'entry.get("source") == "本地" and self.mode == "local"',
            1)[1].split('entry.get("source") == "本地":', 1)[0]
        self.assertIn("self.ensure_tunnel_then(", local_use)
        # Local use reads assets/weights in place: no copy to a
        # fixed C: folder (Td's C drive is nearly full).
        self.assertNotIn("shutil.copy2", local_use)
        self.assertNotIn(".rvclink", local_use)
        self.assertIn("_refresh_articulation_gate", window)
        self.assertIn("未检测到咬字算法", window)
        self.assertIn("局域网延迟", window)


    def test_refresh_local_python_no_undefined_local(self):
        # Regression (build-86/88): a copy of the mode-switch
        # precision-cell block landed in _refresh_local_python
        # referencing undefined `local`; _start_local called it
        # outside try/except, so 启动本地服务 silently did nothing
        # and no QR appeared.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        body = window.split("def _refresh_local_python(self):", 1)[1].split(
            "def _local_server", 1)[0]
        self.assertNotIn("not local", body)
        start = window.split("def _start_local(self):", 1)[1].split(
            "def _show_qr", 1)[0]
        self.assertIn("try:\n            python = "
                      "self._refresh_local_python()", start)

    def test_local_model_list_shows_in_use(self):
        # Regression (build-90 audit): local rows are scanned from
        # assets/weights client-side with state 可用, while the
        # server's 已加载 report lands in remote_models which local
        # mode never renders -- so 使用中 never appeared after 使用.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        self.assertIn("_local_current_model", window)
        setter = window.split("def _set_remote_models", 1)[1].split(
            "def refresh_remote_models", 1)[0]
        self.assertIn("_local_current_model", setter)
        self.assertIn("已加载", setter)

    def test_stop_and_root_change_clear_in_use(self):
        # Regression (build-91 audit): _local_current_model was only
        # ever set from the server report, never cleared, so after
        # 停止本地服务 (or picking another root) the list kept
        # showing ● 使用中 for a model nothing was serving.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        stop = window.split("def _stop_local(self):", 1)[1].split(
            "def _update_mode_buttons", 1)[0]
        self.assertIn("self._local_current_model = None", stop)
        self.assertIn("self.refresh_model_list()", stop)
        pick = window.split("def _pick_local_root(self):", 1)[1].split(
            "def _find_under_root", 1)[0]
        self.assertIn("self._local_current_model = None", pick)

    def test_model_list_container_is_mode_specific(self):
        # Regression (build-100): removing the shared QScrollArea
        # made cloud compact but also took away local mode's
        # height-limited scrolling list, which Td said to keep.
        # Cloud must not wrap the list in QScrollArea at all;
        # local must. Import dialog defaults to RVCCloudModels.
        window = (Path(__file__).resolve().parent.parent
                  / "src" / "client_qt" / "window.py").read_text(
                      encoding="utf-8")
        self.assertIn("def _apply_model_list_container(self):", window)
        body = window.split(
            "def _apply_model_list_container(self):", 1)[1].split(
            "def refresh_model_list", 1)[0]
        self.assertIn("scroll.setWidget(widget)", body)
        self.assertIn("scroll.takeWidget()", body)
        self.assertIn("body.insertWidget(0, widget)", body)
        switch = window.split("def _switch_mode(self, mode):", 1)[1]
        self.assertIn("self._apply_model_list_container()", switch)
        imp = window.split("def import_model(self):", 1)[1].split(
            "def open_models_dir", 1)[0]
        self.assertIn('"RVCCloudModels"', imp)
        self.assertIn("str(directory)", imp)
        self.assertNotIn('".pth / .index)", ""', imp)

    def test_find_model_files_weights_subfolder_and_indices(self):
        import tempfile
        from server.rvc_server import find_model_files, scan_models
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            weights = root / "assets" / "weights" / "sub"
            indices = root / "assets" / "indices"
            weights.mkdir(parents=True); indices.mkdir(parents=True)
            (weights / "voice.pth").write_bytes(b"x")
            (indices / "voice.index").write_bytes(b"y")
            pth, index = find_model_files(
                root / "assets" / "weights", "voice")
            self.assertEqual(pth, weights / "voice.pth")
            self.assertEqual(index, indices / "voice.index")
            rows = scan_models(root / "assets" / "weights")
            self.assertEqual([r["name"] for r in rows], ["voice"])
            self.assertTrue(rows[0]["has_index"])


if __name__ == "__main__":
    unittest.main()

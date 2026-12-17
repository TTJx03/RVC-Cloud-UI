"""Deps verification + passthrough-warning tests (2026-12-15 incident).

No network/SSH: pure helpers plus a mocked SSH client for the
install flow.  The incident: filtered py312 requirements failed pip
wholesale on the py3.10 image, deploy still reported success, and
the engine silently fell back to passthrough pitch-shift.
"""

import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client import cloud


class TestParseMissingModules(unittest.TestCase):
    def test_parses_missing_lines(self):
        out = ("OK faiss\nMISSING soundfile: No module named 'soundfile'\n"
               "MISSING librosa: No module named 'librosa'\nOK scipy\n")
        self.assertEqual(cloud.parse_missing_modules(out),
                         ["soundfile", "librosa"])

    def test_empty_and_garbage(self):
        self.assertEqual(cloud.parse_missing_modules(""), [])
        self.assertEqual(cloud.parse_missing_modules("hello\n"), [])

    def test_dedupes(self):
        out = "MISSING faiss: x\nMISSING faiss: y\n"
        self.assertEqual(cloud.parse_missing_modules(out), ["faiss"])


class TestClassifyDepsStatus(unittest.TestCase):
    def test_missing_is_failure_with_names_and_tail(self):
        ok, status = cloud.classify_deps_status(
            ["faiss", "soundfile"], pip_code=1, pip_tail="ERROR: boom")
        self.assertFalse(ok)
        self.assertIn("依赖验证失败", status)
        self.assertIn("faiss", status)
        self.assertIn("soundfile", status)
        self.assertIn("ERROR: boom", status)

    def test_all_present_ok(self):
        ok, status = cloud.classify_deps_status([], pip_code=0)
        self.assertTrue(ok)
        self.assertIn("依赖验证通过", status)

    def test_pip_failed_but_imports_ok_is_not_fatal(self):
        ok, status = cloud.classify_deps_status([], pip_code=1)
        self.assertTrue(ok)
        self.assertIn("退出码 1", status)


class TestOnlyFcpeMissing(unittest.TestCase):
    def test_only_fcpe(self):
        self.assertTrue(cloud.only_fcpe_missing(["torchfcpe"]))
        self.assertTrue(cloud.only_fcpe_missing(
            ["torchfcpe", "einops"]))

    def test_core_missing(self):
        self.assertFalse(cloud.only_fcpe_missing(["faiss"]))
        self.assertFalse(cloud.only_fcpe_missing(
            ["torchfcpe", "faiss"]))
        self.assertFalse(cloud.only_fcpe_missing([]))
        self.assertEqual(
            cloud.core_missing_modules(["torchfcpe", "faiss"]),
            ["faiss"])


class TestVerifiedImage(unittest.TestCase):
    def test_verified(self):
        self.assertTrue(cloud.is_verified_image("3.10.8", "2.1.2+cu118"))

    def test_other_images(self):
        self.assertFalse(cloud.is_verified_image("3.12.1", "2.7.1+cu118"))
        self.assertFalse(cloud.is_verified_image("3.10.8", "2.7.1"))
        self.assertFalse(cloud.is_verified_image("", ""))

    def test_parse_probe(self):
        self.assertEqual(cloud.parse_env_probe("3.10.8 2.1.2+cu118\n"),
                         ("3.10.8", "2.1.2+cu118"))
        self.assertEqual(cloud.parse_env_probe("3.10.8"), ("3.10.8", ""))
        self.assertEqual(cloud.parse_env_probe(""), ("", ""))


class TestImportCheckCommand(unittest.TestCase):
    def test_command_targets_venv_and_modules(self):
        cmd = cloud.build_import_check_command("/root/autodl-tmp/rvc-cloud")
        self.assertIn(".venv/bin/python", cmd)
        for module in cloud.REQUIRED_RVC_MODULES:
            self.assertIn(module, cmd)
        self.assertIn("MISSING", cmd)


class TestPassthroughWarning(unittest.TestCase):
    def test_rvc_mode_never_warns(self):
        status = {"mode": "rvc", "model": "SuanNai.pth",
                  "model_loaded": True, "inference_verified": False,
                  "reason": "已导入流式管线"}
        self.assertIsNone(cloud.passthrough_warning(status))

    def test_missing_module_warns_with_reason_and_advice(self):
        status = {"mode": "passthrough", "model": "SuanNai.pth",
                  "model_loaded": False,
                  "reason": "未能加载 RVC 流式管线, 使用直通引擎。"
                            "尝试结果: infer.rtrvc.RVC: "
                            "No module named 'faiss'"}
        warning = cloud.passthrough_warning(status)
        self.assertIsNotNone(warning)
        self.assertIn("直通假变声", warning)
        self.assertIn("faiss", warning)
        self.assertIn("环境修复", warning)

    def test_model_selected_but_not_loaded_warns(self):
        status = {"mode": "passthrough", "model": "SuanNai.pth",
                  "model_loaded": False, "reason": "模型已记录但管线未就绪"}
        self.assertIsNotNone(cloud.passthrough_warning(status))

    def test_waiting_for_model_selection_does_not_warn(self):
        status = {"mode": "passthrough", "model": None,
                  "model_loaded": False,
                  "reason": "RVC 包尚未加载 (等待选择模型/首个音频块)"}
        self.assertIsNone(cloud.passthrough_warning(status))

    def test_engine_name_fallback(self):
        self.assertIsNotNone(cloud.passthrough_warning(
            None, "passthrough (RVC 包未就绪)"))
        self.assertIsNone(cloud.passthrough_warning(None, "rvc-package"))
        self.assertIsNone(cloud.passthrough_warning(None, ""))


class _FakeSFTPFile:
    def __init__(self, store, path):
        self.store, self.path = store, path

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, text):
        self.store[self.path] = self.store.get(self.path, "") + text


class _FakeSFTP:
    def __init__(self, store):
        self.store = store

    def open(self, path, mode="r"):
        return _FakeSFTPFile(self.store, path)

    def close(self):
        pass


class _FakeClient:
    def __init__(self):
        self.files = {}

    def open_sftp(self):
        return _FakeSFTP(self.files)


class TestInstallFlow(unittest.TestCase):
    """Mocked SSH: pip outcomes + import-check outcomes per attempt."""

    def _run_install(self, probe, requirements, pip_results,
                     import_outputs, venv_exists=False,
                     fcpe_results=None, env_pack_url="",
                     env_results=None, env_sha=None):
        client = _FakeClient()
        logs = []
        fcpe_iter = iter(fcpe_results or [])
        env_iter = iter(env_results or [])

        def fake_run(_client, command, timeout=120):
            if command.startswith("test -x ") and ".venv" in command:
                return (0, "yes\n", "") if venv_exists else (1, "", "")
            if "torch.__version__" in command:
                return 0, probe, ""
            if command.startswith("cat "):
                if requirements is None:
                    return 1, "", "no such file"
                return 0, requirements, ""
            if "MISSING" in command:  # import check script
                return 0, import_outputs.pop(0), ""
            if command.startswith("sha256sum "):
                digest = env_sha or cloud.ENV_PACK_SHA256_NORMAL
                return 0, f"{digest}  archive.tar.gz\n", ""
            raise AssertionError(command)

        pip_iter = iter(pip_results)

        def fake_streaming(_client, _command, what, _log, timeout=3600):
            if "环境包" in what:  # env-pack download/extract
                return next(env_iter)
            if "fcpe" in what:  # auxiliary --no-deps install
                return next(fcpe_iter, (0, "ok"))
            return next(pip_iter)

        with mock.patch.object(cloud, "_run", fake_run), \
                mock.patch.object(cloud, "_run_streaming",
                                  fake_streaming):
            ok, status = cloud._install_package_dependencies(
                client, "/root/autodl-tmp/rvc-cloud",
                "/root/autodl-tmp/rvc-cloud/rvc-package/RVC",
                logs.append, env_pack_url=env_pack_url)
        return ok, status, client, logs

    def test_verified_image_uses_pinned_set(self):
        ok, status, client, _logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.12.0\nnumpy==2.0.0\n",
            pip_results=[(0, "ok")],
            import_outputs=["OK faiss\nOK soundfile\n"])
        self.assertTrue(ok)
        written = "".join(client.files.values())
        self.assertIn("faiss-cpu==1.9.0", written)
        self.assertIn("torchaudio==2.1.2+cu118", written)
        self.assertNotIn("faiss-cpu==1.12.0", written)

    def test_pip_wholesale_failure_is_not_success(self):
        # The incident: pip fails, modules missing after both attempts.
        missing = "".join(f"MISSING {m}: No module named '{m}'\n"
                          for m in cloud.REQUIRED_RVC_MODULES)
        ok, status, _client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.12.0\n",
            pip_results=[(1, "ERROR: No matching distribution"),
                         (1, "ERROR: No matching distribution")],
            import_outputs=[missing, missing])
        self.assertFalse(ok)
        self.assertIn("依赖验证失败", status)
        self.assertIn("faiss", status)
        self.assertTrue(any("警告" in line for line in logs))

    def test_fallback_set_recovers(self):
        missing = "MISSING faiss: No module named 'faiss'\n"
        ok, _status, client, _logs = self._run_install(
            probe="3.12.1 2.7.1+cu128",
            requirements="faiss-cpu==1.12.0\n",
            pip_results=[(1, "ERROR"), (0, "ok")],
            import_outputs=[missing, "OK faiss\n"])
        self.assertTrue(ok)
        self.assertGreaterEqual(len(client.files), 2)  # both sets
        self.assertIn("torchfcpe", "".join(client.files.values()))

    def test_only_torchfcpe_missing_never_falls_back(self):
        # 2026-12-16 live: verified set OK, only torchfcpe missing,
        # yet the full filtered set was installed (20+ min deploy).
        ok, _status, client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[(0, "ok")],  # filtered set must never run
            import_outputs=[
                "MISSING torchfcpe: No module named 'torchfcpe'\n",
                "OK faiss\nOK torchfcpe\n"])
        self.assertTrue(ok)
        written = "".join(client.files.values())
        self.assertNotIn("faiss-cpu==1.16.1", written)
        self.assertTrue(any("只补装 fcpe" in line for line in logs))

    def test_only_fcpe_still_missing_after_retry_is_failure(self):
        missing = "MISSING torchfcpe: No module named 'torchfcpe'\n"
        ok, status, client, _logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[(0, "ok")],
            import_outputs=[missing, missing])
        self.assertFalse(ok)
        self.assertIn("torchfcpe", status)
        self.assertNotIn("faiss-cpu==1.16.1",
                         "".join(client.files.values()))

    def test_fcpe_pip_failure_is_loud_and_retried(self):
        ok, _status, _client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements=None,
            pip_results=[(0, "ok")],
            import_outputs=["OK faiss\nOK torchfcpe\n"],
            fcpe_results=[(1, "ERROR: mirror timeout"), (0, "ok")])
        self.assertTrue(ok)
        self.assertTrue(any("fcpe 依赖安装失败" in line
                            for line in logs))

    def test_cached_venv_skips_pip_entirely(self):
        ok, _status, client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[],  # any pip call would raise StopIteration
            import_outputs=["OK faiss\nOK torchfcpe\n"],
            venv_exists=True)
        self.assertTrue(ok)
        self.assertEqual(client.files, {})
        self.assertTrue(any("跳过 pip" in line for line in logs))

    def test_cached_venv_only_fcpe_missing_installs_chain_only(self):
        ok, _status, client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[],
            import_outputs=[
                "MISSING torchfcpe: No module named 'torchfcpe'\n",
                "OK faiss\nOK torchfcpe\n"],
            venv_exists=True)
        self.assertTrue(ok)
        written = "".join(client.files.values())
        self.assertIn("torchfcpe", written)
        self.assertNotIn("faiss-cpu", written)

    def test_env_pack_verified_skips_pip(self):
        ok, _status, client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[],  # any pip call would raise StopIteration
            import_outputs=["OK faiss\nOK torchfcpe\n"],
            env_pack_url=cloud.ENV_PACK_URL_NORMAL,
            env_results=[(0, "downloaded"), (0, "extracted")])
        self.assertTrue(ok)
        self.assertEqual(client.files, {})
        self.assertTrue(any("环境包" in line and "跳过 pip" in line
                            for line in logs))
        self.assertTrue(any("环境包阶段结束" in line for line in logs))

    def test_env_pack_stale_hash_warns_loudly(self):
        # 2026-12-17: ModelScope served the old pack without av;
        # deploy silently spent ~2 min on pip补装.
        ok, _status, _client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[],
            import_outputs=["OK faiss\nOK torchfcpe\n"],
            env_pack_url=cloud.ENV_PACK_URL_NORMAL,
            env_results=[(0, "downloaded"), (0, "extracted")],
            env_sha="1ffc61fdaa231de29b455f83d6b5f622be86634e2e87c447e32fc61fc73dc579")
        self.assertTrue(ok)
        self.assertTrue(any("环境包哈希与预期不一致" in line
                            for line in logs))

    def test_env_pack_download_failure_falls_back_to_pip(self):
        ok, _status, client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[(0, "ok")],
            import_outputs=["OK faiss\nOK torchfcpe\n"],
            env_pack_url=cloud.ENV_PACK_URL_NORMAL,
            env_results=[(1, "ERROR: 404")])
        self.assertTrue(ok)
        self.assertIn("faiss-cpu==1.9.0", "".join(client.files.values()))
        self.assertTrue(any("环境包下载失败" in line and "回退 pip" in line
                            for line in logs))

    def test_env_pack_import_failure_falls_back_to_pip(self):
        missing = "MISSING faiss: No module named 'faiss'\n"
        ok, _status, client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements="faiss-cpu==1.16.1\n",
            pip_results=[(0, "ok")],
            import_outputs=[missing, "OK faiss\nOK torchfcpe\n"],
            env_pack_url=cloud.ENV_PACK_URL_NORMAL,
            env_results=[(0, "downloaded"), (0, "extracted")])
        self.assertTrue(ok)
        self.assertIn("faiss-cpu==1.9.0", "".join(client.files.values()))
        self.assertTrue(any("环境包导入检查未通过" in line
                            for line in logs))

    def test_cached_venv_skips_env_pack_too(self):
        ok, _status, _client, logs = self._run_install(
            probe="3.10.8 2.1.2+cu118",
            requirements=None,
            pip_results=[],
            import_outputs=["OK faiss\nOK torchfcpe\n"],
            venv_exists=True,
            env_pack_url=cloud.ENV_PACK_URL_NORMAL,
            env_results=[])  # env download would raise StopIteration
        self.assertTrue(ok)
        self.assertTrue(any("缓存环境" in line for line in logs))

    def test_no_rvc_root_is_failure(self):
        ok, status = cloud._install_package_dependencies(
            _FakeClient(), "/root/autodl-tmp/rvc-cloud", None,
            lambda _msg: None)
        self.assertFalse(ok)
        self.assertIn("直通", status)


if __name__ == "__main__":
    unittest.main()

"""CUDA Graph enablement in the server adapter (2026-12-17).

The EA package gates graph calls on env RVC_CUDA_GRAPH=1, set only
by configs/config.py which the server never imports.  The adapter
must configure it itself, respect an explicit opt-out, and never
fail loading when the module/device does not support graphs.
"""
import os
import sys
import types
import unittest
from unittest import mock

sys.path.insert(0, "src")
from server.rvc_engine_adapter import RVCPackageEngine  # noqa: E402


def _fake_torch(cuda=True):
    torch = types.ModuleType("torch")
    torch.cuda = types.SimpleNamespace(
        is_available=lambda: cuda, current_device=lambda: 0)
    torch.device = lambda *a: ("cuda", a[-1] if a else 0)
    return torch


class TestConfigureCudaGraph(unittest.TestCase):
    def _engine(self):
        return RVCPackageEngine(package_root="/nonexistent")

    def test_enables_when_probe_passes(self):
        calls = []
        module = types.ModuleType("tools.cuda_graph")
        module.configure_cuda_graph = lambda dev: calls.append(dev) or True
        with mock.patch.dict(sys.modules,
                             {"torch": _fake_torch(),
                              "tools.cuda_graph": module}), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RVC_CUDA_GRAPH", None)
            engine = self._engine()
            engine._configure_cuda_graph()
        self.assertTrue(engine._cuda_graph)
        self.assertTrue(engine.status()["cuda_graph"])
        self.assertEqual(len(calls), 1)

    def test_explicit_opt_out_respected(self):
        with mock.patch.dict(os.environ, {"RVC_CUDA_GRAPH": "0"}):
            engine = self._engine()
            engine._configure_cuda_graph()
        self.assertFalse(engine._cuda_graph)

    def test_missing_module_is_not_fatal(self):
        with mock.patch.dict(sys.modules, {"torch": _fake_torch()}), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RVC_CUDA_GRAPH", None)
            sys.modules.pop("tools.cuda_graph", None)
            engine = self._engine()
            engine._configure_cuda_graph()  # must not raise
        self.assertFalse(engine._cuda_graph)

    def test_no_cuda_skips(self):
        with mock.patch.dict(sys.modules, {"torch": _fake_torch(False)}), \
                mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop("RVC_CUDA_GRAPH", None)
            engine = self._engine()
            engine._configure_cuda_graph()
        self.assertFalse(engine._cuda_graph)


if __name__ == "__main__":
    unittest.main()


class TestDeviceAndHalf(unittest.TestCase):
    def _run(self, capability, name, mem_gb=11):
        torch = types.ModuleType("torch")
        torch.cuda = types.SimpleNamespace(
            is_available=lambda: True,
            get_device_capability=lambda i: capability,
            get_device_name=lambda i: name,
            get_device_properties=lambda i: types.SimpleNamespace(
                total_memory=int(mem_gb * 1024 ** 3)))
        with mock.patch.dict(sys.modules, {"torch": torch}):
            return RVCPackageEngine._device_and_half()

    def test_modern_gpu_fp16(self):
        self.assertEqual(self._run((7, 5), "RTX 2080 Ti"), ("cuda:0", True))

    def test_pascal_fp32(self):
        self.assertEqual(self._run((6, 1), "GTX 1080"), ("cuda:0", False))

    def test_16_series_fp32(self):
        self.assertEqual(self._run((7, 5), "GTX 1660"), ("cuda:0", False))

    def test_small_gpu_cpu(self):
        self.assertEqual(self._run((7, 5), "GTX 1650", mem_gb=2),
                         ("cpu", False))

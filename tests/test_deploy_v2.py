"""v2 tests: GPU selection, ModelScope deploy helpers, engine adapter.

No network, no SSH, no downloads: everything here exercises the pure
functions and command builders behind the one-click deploy.
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client import cloud
from client.config import (
    DEFAULT_PARAMS, GPU_TYPES as CONFIG_GPU_TYPES, load_config,
    normalize_gpu_type as config_normalize, save_config,
)
from server.engine import PassthroughEngine, create_engine
from server.rvc_engine_adapter import RVCPackageEngine


class TestGPURecommendation(unittest.TestCase):
    def test_normal_cards(self):
        for name in ("NVIDIA GeForce RTX 4090 D",
                     "NVIDIA GeForce RTX 4090",
                     "NVIDIA GeForce RTX 4070 Ti",
                     "NVIDIA GeForce RTX 3090",
                     "NVIDIA A100-SXM4-40GB",
                     ""):
            self.assertEqual(cloud.recommend_gpu_type(name),
                             cloud.GPU_TYPE_NORMAL, name)

    def test_50_series_cards(self):
        for name in ("NVIDIA GeForce RTX 5090",
                     "NVIDIA GeForce RTX 5080",
                     "NVIDIA GeForce RTX 5070 Ti",
                     "NVIDIA GeForce RTX 5060",
                     "RTX 5090 D"):
            self.assertEqual(cloud.recommend_gpu_type(name),
                             cloud.GPU_TYPE_50, name)

    def test_multiline_nvidia_smi_output(self):
        output = "NVIDIA GeForce RTX 5070\n"
        self.assertEqual(cloud.recommend_gpu_type(output),
                         cloud.GPU_TYPE_50)

    def test_package_selection_urls_exact(self):
        normal = cloud.package_for_gpu_type("普通 Nvidia")
        self.assertEqual(
            normal["url"],
            "https://www.modelscope.cn/models/TTJX03/"
            "rvc-windows-packages/resolve/master/RVC20260718NvidiaEA.zip")
        self.assertEqual(normal["filename"], "RVC20260718NvidiaEA.zip")
        fifty = cloud.package_for_gpu_type("50 系")
        self.assertEqual(
            fifty["url"],
            "https://www.modelscope.cn/models/TTJX03/"
            "rvc-windows-packages/resolve/master/RVC20260718Nvidia50x0EA.zip")
        self.assertEqual(fifty["filename"], "RVC20260718Nvidia50x0EA.zip")
        # Unknown values fall back to the normal package, never crash.
        self.assertEqual(cloud.package_for_gpu_type("bogus")["url"],
                         normal["url"])
        self.assertEqual(cloud.package_for_gpu_type(None)["gpu_type"],
                         cloud.GPU_TYPE_NORMAL)

    def test_gpu_type_strings_in_sync(self):
        self.assertEqual(CONFIG_GPU_TYPES, cloud.GPU_TYPES)
        for value in ("50系", "50", " 普通 Nvidia ", "50 系", "junk", None):
            self.assertEqual(config_normalize(value),
                             cloud.normalize_gpu_type(value), repr(value))


class TestFindRVCRoot(unittest.TestCase):
    def test_flat_tree(self):
        paths = [
            "/root/autodl-tmp/rvc-cloud/rvc-package/pkg/infer-web.py",
            "/root/autodl-tmp/rvc-cloud/rvc-package/pkg/configs",
            "/root/autodl-tmp/rvc-cloud/rvc-package/pkg/assets",
            "/root/autodl-tmp/rvc-cloud/rvc-package/pkg/tools",
        ]
        self.assertEqual(
            cloud.find_rvc_root(paths),
            "/root/autodl-tmp/rvc-cloud/rvc-package/pkg")

    def test_nested_tree(self):
        base = "/install/rvc-package/RVC20260723Nvidia"
        paths = [
            f"{base}/RVC20260723Nvidia/README.md",
            f"{base}/RVC20260723Nvidia/RVC/infer-web.py",
            f"{base}/RVC20260723Nvidia/RVC/configs/config.py",
            f"{base}/RVC20260723Nvidia/RVC/assets/weights",
            f"{base}/RVC20260723Nvidia/RVC/requirements.txt",
            f"{base}/tools",  # stray marker, must not win
        ]
        self.assertEqual(cloud.find_rvc_root(paths),
                         f"{base}/RVC20260723Nvidia/RVC")

    def test_relative_paths_and_trailing_slashes(self):
        paths = ["pkg/RVC/infer-web.py", "pkg/RVC/configs/",
                 "pkg/RVC/assets/"]
        self.assertEqual(cloud.find_rvc_root(paths), "pkg/RVC")

    def test_no_root_found(self):
        self.assertIsNone(cloud.find_rvc_root([]))
        self.assertIsNone(cloud.find_rvc_root(
            ["/a/tools", "/a/readme.md", "/b/lib"]))
        # A single weak marker is not enough.
        self.assertIsNone(cloud.find_rvc_root(["/a/pkg/requirements.txt"]))

    def test_two_weak_markers_qualify(self):
        self.assertEqual(
            cloud.find_rvc_root(["/a/pkg/configs", "/a/pkg/assets"]),
            "/a/pkg")


class TestCommandBuilders(unittest.TestCase):
    INSTALL = "/root/autodl-tmp/rvc-cloud"

    def test_download_command_resume_and_quoting(self):
        package = cloud.package_for_gpu_type("普通 Nvidia")
        cmd = cloud.build_download_command(
            self.INSTALL, package["url"], package["filename"])
        # aria2c multi-connection first (single curl was the 7+ min
        # bottleneck on the ~10 GB EA zip), curl/wget resume fallback.
        self.assertLess(cmd.index("command -v aria2c"),
                        cmd.index("command -v curl"))
        self.assertIn("aria2c -x 8 -s 8 -k 10M -c", cmd)
        self.assertIn("--file-allocation=none", cmd)
        self.assertIn("curl -L --fail", cmd)
        self.assertIn("-C -", cmd)          # curl resume
        self.assertIn("wget -c", cmd)       # wget resume fallback
        self.assertIn(package["url"], cmd)
        self.assertIn(f"{self.INSTALL}/packages/{package['filename']}", cmd)
        # No apt install attempt for aria2c (slow/risky on rented box).
        self.assertNotIn("apt", cmd)

    def test_download_curl_fallback_only_without_aria2_control(self):
        # A segmented aria2 partial may contain holes; curl appending
        # to it would corrupt the archive, so the curl fallback is
        # guarded on the .aria2 control file being absent.
        cmd = cloud.build_download_command(
            self.INSTALL, "https://example.com/a.zip", "a.zip")
        self.assertIn("[ ! -f /root/autodl-tmp/rvc-cloud/packages/"
                      "a.zip.aria2 ]", cmd)
        self.assertIn("exit $rc", cmd)

    def test_format_elapsed(self):
        self.assertEqual(cloud.format_elapsed(5), "5秒")
        self.assertEqual(cloud.format_elapsed(425), "7分05秒")
        self.assertEqual(cloud.format_elapsed(3725), "1小时02分05秒")

    def test_download_command_rejects_bad_filename(self):
        with self.assertRaises(cloud.CloudError):
            cloud.build_download_command(self.INSTALL, "https://x/y.7z",
                                         "../evil.7z")

    def test_extract_command_tool_order(self):
        archive = f"{self.INSTALL}/packages/RVC20260723Nvidia.7z"
        extract = f"{self.INSTALL}/rvc-package/RVC20260723Nvidia"
        cmd = cloud.build_extract_command(self.INSTALL, archive, extract)
        # 7z/7zz first, then py7zr (existing, then pip install), apt last.
        self.assertLess(cmd.index("command -v 7z"),
                        cmd.index("command -v 7zz"))
        self.assertLess(cmd.index("command -v 7zz"),
                        cmd.index("import py7zr"))
        self.assertLess(cmd.index("import py7zr"),
                        cmd.index("pip install --user py7zr"))
        self.assertLess(cmd.index("pip install --user py7zr"),
                        cmd.index("apt-get install -y p7zip-full"))
        self.assertIn(archive, cmd)
        self.assertIn(extract, cmd)

    def test_extract_command_rejects_outside_install_dir(self):
        with self.assertRaises(cloud.CloudError):
            cloud.build_extract_command(
                self.INSTALL, "/etc/passwd.7z", f"{self.INSTALL}/x")
        with self.assertRaises(cloud.CloudError):
            cloud.build_extract_command(
                self.INSTALL, f"{self.INSTALL}/packages/a.7z", "/tmp/x")

    def test_install_dir_guard(self):
        for bad in ("/", "/root", "/home", "/etc", "/usr/local",
                    "relative/path", "/root/../etc", "/root/autodl-tmp;rm",
                    "/root/$(reboot)", "~/rvc", "/root/a b`id`"):
            with self.assertRaises(cloud.CloudError, msg=bad):
                cloud._validate_install_dir(bad)
        self.assertEqual(cloud._validate_install_dir(self.INSTALL + "/"),
                         self.INSTALL)
        self.assertEqual(cloud._validate_install_dir("/data/rvc"), "/data/rvc")

    def test_delete_command_guards(self):
        cmd = cloud.build_delete_command(self.INSTALL)
        self.assertIn("readlink -f", cmd)
        self.assertIn("rm -rf --", cmd)
        self.assertIn(self.INSTALL, cmd)
        for bad in ("/", "/root", "/etc", "relative"):
            with self.assertRaises(cloud.CloudError, msg=bad):
                cloud.build_delete_command(bad)

    def test_quoting_of_paths_with_spaces(self):
        install = "/root/my dir/rvc-cloud"
        cmd = cloud.build_download_command(
            install, "https://example.com/a b.7z", "a.7z")
        self.assertIn("'/root/my dir/rvc-cloud/packages'", cmd)
        self.assertIn("'https://example.com/a b.7z'", cmd)


class TestFilterRequirements(unittest.TestCase):
    def test_windows_and_torch_filtered(self):
        text = "\n".join([
            "# comment",
            "numpy==1.26.4",
            "pywin32==306",
            "torch==2.1.2+cu118",
            "torchaudio",
            "gradio==4.0.0; sys_platform == 'win32'",
            "librosa==0.10.1",
            "-e git+https://example.com/repo#egg=x",
            "fairseq @ file:///local/fairseq.whl",
            "soundfile",
        ])
        kept, skipped = cloud.filter_requirements(text)
        # torchaudio is kept: it is NOT in the AutoDL image (verified
        # live) and infer.rtrvc imports it.
        self.assertEqual(kept, ["numpy==1.26.4", "torchaudio",
                                "librosa==0.10.1", "soundfile"])
        skipped_text = "\n".join(skipped)
        for name in ("pywin32", "torch", "gradio"):
            self.assertIn(name, skipped_text)

    def test_empty_requirements(self):
        self.assertEqual(cloud.filter_requirements(""), ([], []))
        self.assertEqual(cloud.filter_requirements("# only\n"), ([], []))


class TestGPUConfigPersistence(unittest.TestCase):
    def test_gpu_type_roundtrip_and_secrets_stripped(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config({
                "gpu_type": "50 系",
                "cloud_password": "SECRET_PW",
                "server_token": "SECRET_TOKEN",
                "autodl_token": "SECRET_AD",
                "params": dict(DEFAULT_PARAMS),
            }, path)
            raw = path.read_text(encoding="utf-8")
            for secret in ("SECRET_PW", "SECRET_TOKEN", "SECRET_AD"):
                self.assertNotIn(secret, raw)
            loaded = load_config(path)
            self.assertEqual(loaded["gpu_type"], "50 系")

    def test_gpu_type_default_and_normalisation(self):
        with tempfile.TemporaryDirectory() as tmp:
            loaded = load_config(Path(tmp) / "missing.json")
            self.assertEqual(loaded["gpu_type"], "普通 Nvidia")
            path = Path(tmp) / "config.json"
            save_config({"gpu_type": "50系"}, path)
            self.assertEqual(load_config(path)["gpu_type"], "50 系")
            save_config({"gpu_type": "nonsense"}, path)
            self.assertEqual(load_config(path)["gpu_type"], "普通 Nvidia")


class TestEngineAdapterFallback(unittest.TestCase):
    PCM = (b"\x00\x10" * 480)

    def test_missing_root_falls_back_with_reason(self):
        engine = RVCPackageEngine("/nonexistent/rvc-root")
        out, stats = engine.process_audio(self.PCM, {}, 48000)
        self.assertEqual(len(out), len(self.PCM))
        status = engine.status()
        self.assertEqual(status["mode"], "passthrough")
        self.assertIn("不存在", status["reason"])
        self.assertEqual(stats["engine_status"]["mode"], "passthrough")
        self.assertFalse(status["inference_verified"])

    def test_no_root_configured(self):
        engine = RVCPackageEngine("")
        engine.package_root = ""
        status = engine.status()
        self.assertEqual(status["mode"], "passthrough")
        self.assertIn("RVC_PACKAGE_ROOT", status["reason"])

    def test_marker_only_tree_reports_pipeline_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp) / "RVC"
            (root / "configs").mkdir(parents=True)
            (root / "assets").mkdir()
            (root / "infer-web.py").write_text("# stub\n", encoding="utf-8")
            engine = RVCPackageEngine(str(root))
            engine.set_model(str(root / "voice.pth"), None)
            status = engine.status()
            # No importable streaming pipeline in the stub tree, so it
            # must stay passthrough and say why.
            self.assertEqual(status["mode"], "passthrough")
            self.assertIn("直通", status["reason"])
            out, _stats = engine.process_audio(
                self.PCM, {"extensions": {"future": 1}}, 48000)
            self.assertEqual(len(out), len(self.PCM))

    def test_create_engine_priority(self):
        self.assertIsInstance(create_engine(), PassthroughEngine)
        engine = create_engine(package_root="/nonexistent/rvc")
        self.assertIsInstance(engine, RVCPackageEngine)


if __name__ == "__main__":
    unittest.main()

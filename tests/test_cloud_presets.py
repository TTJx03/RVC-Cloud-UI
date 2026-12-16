"""Multi-provider presets, directory probe, EA package layouts.

No network, no SSH: pure preset/probe/root-detection logic and the
remote command builders behind the cloud page.  (Tunnel auto-create
and friendly 隧道未建立 errors are covered by test_cloud_connection.)
"""

import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client import cloud
from client.config import DEFAULT_PARAMS, load_config, save_config


class TestCloudPresets(unittest.TestCase):
    def test_preset_order_fixed(self):
        self.assertEqual(cloud.CLOUD_PRESETS,
                         ["AutoDL", "优云智算", "自定义配置"])

    def test_autodl_defaults(self):
        d = cloud.preset_defaults("AutoDL", "普通 Nvidia")
        self.assertEqual(d["cloud_install_dir"], "/root/autodl-tmp/rvc-cloud")
        self.assertEqual(d["cloud_user"], "root")
        self.assertEqual(d["cloud_host"], "")
        self.assertEqual(d["cloud_port"], "")
        self.assertEqual(d["cloud_password"], "")
        self.assertTrue(d["cloud_package_url"].endswith(
            "/RVC20260718NvidiaEA.zip"))
        self.assertIn("seetacloud", d["ssh_hint"])
        self.assertIn("PyTorch 2.1.2", d["image_hint"])
        self.assertIn("CUDA 11.8", d["image_hint"])

    def test_youyun_defaults(self):
        d = cloud.preset_defaults("优云智算", "50 系")
        self.assertEqual(d["cloud_install_dir"], "/root/rvc-cloud")
        self.assertEqual(d["cloud_user"], "root")
        self.assertEqual(d["cloud_host"], "")
        self.assertTrue(d["cloud_package_url"].endswith(
            "/RVC20260718Nvidia50x0EA.zip"))
        self.assertIn("优云智算", d["ssh_hint"])
        self.assertIn("核对", d["ssh_hint"])
        self.assertIn("PyTorch 2.1.2", d["image_hint"])

    def test_custom_clears_all_fields(self):
        d = cloud.preset_defaults("自定义配置", "普通 Nvidia")
        for key in ("cloud_host", "cloud_port", "cloud_user",
                    "cloud_password", "cloud_install_dir",
                    "cloud_package_url"):
            self.assertEqual(d[key], "", key)
        self.assertIn("探测", d["ssh_hint"])

    def test_unknown_preset_falls_back_to_autodl(self):
        self.assertEqual(cloud.normalize_cloud_preset("bogus"), "AutoDL")
        self.assertEqual(cloud.normalize_cloud_preset(None), "AutoDL")
        self.assertEqual(cloud.preset_defaults("bogus")["preset"], "AutoDL")

    def test_preset_and_url_persistence(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "config.json"
            save_config({
                "cloud_preset": "优云智算",
                "cloud_package_url": "https://example.com/my.zip",
                "cloud_install_dir": "/workspace/rvc-cloud",
                "cloud_password": "SECRET_PW",
                "params": dict(DEFAULT_PARAMS),
            }, path)
            self.assertNotIn("SECRET_PW", path.read_text(encoding="utf-8"))
            loaded = load_config(path)
            self.assertEqual(loaded["cloud_preset"], "优云智算")
            self.assertEqual(loaded["cloud_package_url"],
                             "https://example.com/my.zip")
            self.assertEqual(loaded["cloud_install_dir"],
                             "/workspace/rvc-cloud")
            default = load_config(Path(tmp) / "missing.json")
            self.assertEqual(default["cloud_preset"], "AutoDL")


class TestPackageFromUrl(unittest.TestCase):
    def test_empty_url_uses_gpu_default(self):
        self.assertEqual(
            cloud.package_from_url("", "50 系")["filename"],
            "RVC20260718Nvidia50x0EA.zip")
        self.assertEqual(
            cloud.package_from_url("  ", "普通 Nvidia")["url"],
            cloud.MODELSCOPE_PACKAGE_URL_NORMAL)

    def test_user_url_wins_and_filename_derived(self):
        pkg = cloud.package_from_url(
            "https://example.com/mirror/My%20RVC.zip?sig=abc", "50 系")
        self.assertEqual(pkg["filename"], "My RVC.zip")
        self.assertEqual(pkg["url"],
                         "https://example.com/mirror/My%20RVC.zip?sig=abc")

    def test_legacy_7z_url_accepted(self):
        pkg = cloud.package_from_url("https://example.com/old.7z")
        self.assertEqual(pkg["filename"], "old.7z")

    def test_bad_urls_rejected(self):
        for bad in ("ftp://example.com/a.zip", "example.com/a.zip",
                    "https://example.com/a.tar.gz",
                    "https://example.com/"):
            with self.assertRaises(cloud.CloudError, msg=bad):
                cloud.package_from_url(bad)


class TestProbeLogic(unittest.TestCase):
    def test_candidates_priority_and_user(self):
        self.assertEqual(
            cloud.probe_candidates("alice"),
            ["/root/autodl-tmp", "/root", "/home/alice",
             "/workspace", "/data"])
        # Username is sanitised before entering the remote command.
        self.assertIn("/home/alice",
                      cloud.probe_candidates("alice; rm -rf /"))

    def test_probe_command(self):
        cmd = cloud.build_probe_command("alice")
        for cand in cloud.probe_candidates("alice"):
            self.assertIn(cand, cmd)
        self.assertIn("WRITABLE", cmd)
        self.assertIn("-w", cmd)

    def test_parse_priority_wins_over_output_order(self):
        out = "WRITABLE /data\nWRITABLE /workspace\nWRITABLE /root\n"
        self.assertEqual(cloud.parse_probe_output(out, "alice"),
                         "/root/rvc-cloud")

    def test_parse_first_writable_and_append(self):
        self.assertEqual(
            cloud.parse_probe_output("WRITABLE /home/alice\n", "alice"),
            "/home/alice/rvc-cloud")
        self.assertEqual(
            cloud.parse_probe_output("WRITABLE /root/autodl-tmp\n", "root"),
            "/root/autodl-tmp/rvc-cloud")

    def test_parse_none_writable(self):
        self.assertIsNone(cloud.parse_probe_output("", "alice"))
        self.assertIsNone(cloud.parse_probe_output("noise\n", "alice"))
        # A writable dir outside the candidate list is ignored.
        self.assertIsNone(
            cloud.parse_probe_output("WRITABLE /tmp\n", "alice"))


class TestRootDetectionEA(unittest.TestCase):
    def test_ea_zip_direct_root(self):
        # RVC20260718NvidiaEA.zip extracts directly to the root.
        base = "/root/rvc-cloud/rvc-package/RVC20260718NvidiaEA"
        paths = [
            base,
            f"{base}/infer",
            f"{base}/infer/modules",
            f"{base}/infer/modules/vc.py",
            f"{base}/configs",
            f"{base}/configs/config.json",
            f"{base}/assets/weights",
            f"{base}/webui.py",
        ]
        self.assertEqual(cloud.find_rvc_root(paths), base)

    def test_old_nested_layout_innermost(self):
        base = "/root/autodl-tmp/rvc-cloud/rvc-package/RVC20260723Nvidia"
        inner = f"{base}/RVC20260718Nvidia"
        paths = [
            base,
            f"{base}/runtime/python.exe",
            inner,
            f"{inner}/infer",
            f"{inner}/infer/modules",
            f"{inner}/configs",
            f"{inner}/webui.py",
            f"{inner}/realtime_gui.py",
        ]
        self.assertEqual(cloud.find_rvc_root(paths), inner)

    def test_infer_modules_feature_alone(self):
        paths = ["/x/pkg/infer/modules/vc.py", "/x/pkg/readme.md"]
        self.assertEqual(cloud.find_rvc_root(paths), "/x/pkg")

    def test_infer_without_configs_or_modules_not_root(self):
        paths = ["/x/pkg/infer", "/x/pkg/infer/rtrvc.py"]
        self.assertIsNone(cloud.find_rvc_root(paths))

    def test_deepest_feature_match_wins(self):
        paths = [
            "/x/infer", "/x/configs",
            "/x/sub/infer", "/x/sub/configs",
        ]
        self.assertEqual(cloud.find_rvc_root(paths), "/x/sub")


class TestExtractChoice(unittest.TestCase):
    INSTALL = "/workspace/rvc-cloud"

    def test_zip_uses_zipfile_then_unzip(self):
        archive = f"{self.INSTALL}/packages/RVC20260718NvidiaEA.zip"
        extract = f"{self.INSTALL}/rvc-package/RVC20260718NvidiaEA"
        cmd = cloud.build_extract_command(self.INSTALL, archive, extract)
        self.assertIn("zipfile", cmd)
        self.assertLess(cmd.index("zipfile"), cmd.index("command -v unzip"))
        self.assertIn("zip-slip", cmd)
        self.assertNotIn("py7zr", cmd)

    def test_7z_keeps_legacy_chain(self):
        archive = f"{self.INSTALL}/packages/old.7z"
        extract = f"{self.INSTALL}/rvc-package/old"
        cmd = cloud.build_extract_command(self.INSTALL, archive, extract)
        self.assertIn("command -v 7z", cmd)
        self.assertIn("py7zr", cmd)
        self.assertNotIn("zipfile", cmd)

    def test_unknown_format_rejected(self):
        with self.assertRaises(cloud.CloudError):
            cloud.build_extract_command(
                self.INSTALL, f"{self.INSTALL}/packages/a.tar.gz",
                f"{self.INSTALL}/rvc-package/a")

    def test_archive_stem(self):
        self.assertEqual(cloud.archive_stem("RVC20260718NvidiaEA.zip"),
                         "RVC20260718NvidiaEA")
        self.assertEqual(cloud.archive_stem("old.7z"), "old")

    def test_empty_work_dir_prompts_instead_of_autodl_default(self):
        with self.assertRaises(cloud.CloudError) as ctx:
            cloud._validate_install_dir("")
        self.assertIn("远程工作目录", str(ctx.exception))
        # Generic (non-AutoDL) work dirs validate fine.
        self.assertEqual(cloud._validate_install_dir("/workspace/rvc-cloud"),
                         "/workspace/rvc-cloud")
        self.assertEqual(cloud._validate_install_dir("/home/alice/rvc-cloud"),
                         "/home/alice/rvc-cloud")


if __name__ == "__main__":
    unittest.main()

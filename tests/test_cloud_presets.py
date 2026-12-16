"""Multi-provider presets, directory probe, EA package layouts.

No network, no SSH: pure preset/probe/root-detection logic and the
remote command builders behind the cloud page.  (Tunnel auto-create
and friendly 隧道未建立 errors are covered by test_cloud_connection.)
"""

import io
import subprocess
import sys
import tarfile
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
            "/RVC20260718NvidiaEA.7z"))
        self.assertEqual(d["cloud_env_pack_url"],
                         cloud.ENV_PACK_URL_NORMAL)
        self.assertTrue(d["cloud_env_pack_url"].endswith(
            "/rvc-env-py310-cu118.tar.gz"))
        self.assertIn("seetacloud", d["ssh_hint"])
        self.assertIn("PyTorch 2.1.2", d["image_hint"])
        self.assertIn("CUDA 11.8", d["image_hint"])

    def test_youyun_defaults(self):
        d = cloud.preset_defaults("优云智算", "50 系")
        self.assertEqual(d["cloud_install_dir"], "/root/rvc-cloud")
        self.assertEqual(d["cloud_user"], "root")
        self.assertEqual(d["cloud_host"], "")
        self.assertTrue(d["cloud_package_url"].endswith(
            "/RVC20260718Nvidia50x0EA.7z"))
        # 50-series env pack not ready yet: empty = pip path.
        self.assertEqual(d["cloud_env_pack_url"], "")
        self.assertIn("优云智算", d["ssh_hint"])
        self.assertIn("核对", d["ssh_hint"])
        self.assertIn("PyTorch 2.1.2", d["image_hint"])

    def test_custom_defaults_are_blank(self):
        # Connection fields blank; internal link defaults (not shown
        # in UI) still follow the GPU type so custom deploys work.
        d = cloud.preset_defaults("自定义配置", "普通 Nvidia")
        for key in ("cloud_host", "cloud_port", "cloud_user",
                    "cloud_password", "cloud_install_dir"):
            self.assertEqual(d[key], "", key)
        self.assertTrue(d["cloud_package_url"].endswith(
            "/RVC20260718NvidiaEA.7z"))
        self.assertEqual(d["cloud_env_pack_url"],
                         cloud.ENV_PACK_URL_NORMAL)
        d50 = cloud.preset_defaults("自定义配置", "50 系")
        self.assertTrue(d50["cloud_package_url"].endswith(
            "/RVC20260718Nvidia50x0EA.7z"))
        self.assertEqual(d50["cloud_env_pack_url"], "")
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
                "cloud_env_pack_url": "https://example.com/env.tar.gz",
                "cloud_install_dir": "/workspace/rvc-cloud",
                "cloud_password": "SECRET_PW",
                "params": dict(DEFAULT_PARAMS),
            }, path)
            self.assertNotIn("SECRET_PW", path.read_text(encoding="utf-8"))
            loaded = load_config(path)
            self.assertEqual(loaded["cloud_preset"], "优云智算")
            self.assertEqual(loaded["cloud_package_url"],
                             "https://example.com/my.zip")
            self.assertEqual(loaded["cloud_env_pack_url"],
                             "https://example.com/env.tar.gz")
            self.assertEqual(loaded["cloud_install_dir"],
                             "/workspace/rvc-cloud")
            default = load_config(Path(tmp) / "missing.json")
            self.assertEqual(default["cloud_preset"], "AutoDL")
            # None = never saved (GUI prefills GPU default); a saved
            # "" (user cleared it) must round-trip as "".
            self.assertIsNone(default["cloud_env_pack_url"])
            save_config({"cloud_env_pack_url": "",
                         "params": dict(DEFAULT_PARAMS)}, path)
            self.assertEqual(load_config(path)["cloud_env_pack_url"], "")


class TestLegacyDefaultMigration(unittest.TestCase):
    """Saved EA .zip defaults (now 404) migrate to .7z defaults."""

    LEGACY_NORMAL = ("https://www.modelscope.cn/models/TTJX03/"
                     "rvc-windows-packages/resolve/master/"
                     "RVC20260718NvidiaEA.zip")
    LEGACY_50 = ("https://www.modelscope.cn/models/TTJX03/"
                 "rvc-windows-packages/resolve/master/"
                 "RVC20260718Nvidia50x0EA.zip")

    def test_legacy_zip_migrates_per_gpu_type(self):
        for legacy in (self.LEGACY_NORMAL, self.LEGACY_50):
            self.assertFalse(cloud.package_url_is_custom(legacy))
            self.assertEqual(
                cloud.migrate_package_url(legacy, "普通 Nvidia"),
                cloud.MODELSCOPE_PACKAGE_URL_NORMAL)
            self.assertEqual(
                cloud.migrate_package_url(legacy, "50 系"),
                cloud.MODELSCOPE_PACKAGE_URL_50)

    def test_current_default_of_other_gpu_follows_selection(self):
        self.assertEqual(
            cloud.migrate_package_url(
                cloud.MODELSCOPE_PACKAGE_URL_50, "普通 Nvidia"),
            cloud.MODELSCOPE_PACKAGE_URL_NORMAL)
        self.assertEqual(cloud.migrate_package_url("", "50 系"),
                         cloud.MODELSCOPE_PACKAGE_URL_50)
        self.assertEqual(cloud.migrate_package_url(None),
                         cloud.MODELSCOPE_PACKAGE_URL_NORMAL)

    def test_custom_link_respected(self):
        custom = "https://example.com/my-rvc.zip"
        self.assertTrue(cloud.package_url_is_custom(custom))
        self.assertEqual(cloud.migrate_package_url(custom, "50 系"),
                         custom)

    def test_env_pack_migration(self):
        self.assertEqual(cloud.migrate_env_pack_url(None, "普通 Nvidia"),
                         cloud.ENV_PACK_URL_NORMAL)
        # Known default follows GPU type; opt-out/custom survive.
        self.assertEqual(
            cloud.migrate_env_pack_url(cloud.ENV_PACK_URL_NORMAL, "50 系"),
            "")
        self.assertFalse(
            cloud.env_pack_url_is_custom(cloud.ENV_PACK_URL_NORMAL))
        self.assertEqual(cloud.migrate_env_pack_url("", "普通 Nvidia"), "")
        self.assertTrue(cloud.env_pack_url_is_custom(""))
        custom = "https://example.com/env.tar.gz"
        self.assertEqual(cloud.migrate_env_pack_url(custom, "50 系"),
                         custom)

    def test_preset_switch_migrates_legacy_despite_edited_flag(self):
        current = dict(TestApplyPresetToFields.ENTERED,
                       cloud_package_url=self.LEGACY_NORMAL)
        merged = cloud.apply_preset_to_fields(
            current, "自定义配置", "普通 Nvidia",
            previous_preset="AutoDL", package_url_edited=True)
        self.assertEqual(merged["cloud_package_url"],
                         cloud.MODELSCOPE_PACKAGE_URL_NORMAL)


class TestApplyPresetToFields(unittest.TestCase):
    """Preset switches preserve user-entered connection fields."""

    ENTERED = {
        "cloud_host": "connect.example.com",
        "cloud_port": "16190",
        "cloud_user": "alice",
        "cloud_password": "session-secret",
        "cloud_key_path": "/home/alice/.ssh/id_ed25519",
        "ssh_command": "ssh -p 16190 alice@connect.example.com",
        "cloud_install_dir": "/root/autodl-tmp/rvc-cloud",
        "cloud_package_url": cloud.MODELSCOPE_PACKAGE_URL_NORMAL,
        "cloud_env_pack_url": cloud.ENV_PACK_URL_NORMAL,
    }

    def test_connection_fields_preserved_for_every_preset(self):
        for preset in cloud.CLOUD_PRESETS:
            merged = cloud.apply_preset_to_fields(
                dict(self.ENTERED), preset, "普通 Nvidia",
                previous_preset="AutoDL")
            for key in cloud.PRESET_PRESERVED_FIELDS:
                self.assertEqual(merged[key], self.ENTERED[key],
                                 f"{preset} cleared {key}")
            self.assertEqual(merged["preset"], preset)

    def test_empty_username_prefilled_but_entered_kept(self):
        current = dict(self.ENTERED, cloud_user="")
        merged = cloud.apply_preset_to_fields(
            current, "优云智算", previous_preset="AutoDL")
        self.assertEqual(merged["cloud_user"], "root")
        merged = cloud.apply_preset_to_fields(
            dict(self.ENTERED), "优云智算", previous_preset="AutoDL")
        self.assertEqual(merged["cloud_user"], "alice")

    def test_work_dir_follows_default_only_when_still_default(self):
        # Still the AutoDL default -> follows 优云智算 default.
        merged = cloud.apply_preset_to_fields(
            dict(self.ENTERED), "优云智算", previous_preset="AutoDL")
        self.assertEqual(merged["cloud_install_dir"], "/root/rvc-cloud")
        # Manually edited -> preserved across presets incl. custom.
        current = dict(self.ENTERED,
                       cloud_install_dir="/data/my-rvc")
        for preset in cloud.CLOUD_PRESETS:
            merged = cloud.apply_preset_to_fields(
                current, preset, previous_preset="AutoDL")
            self.assertEqual(merged["cloud_install_dir"], "/data/my-rvc",
                             preset)
        # Empty -> new preset default.
        merged = cloud.apply_preset_to_fields(
            dict(self.ENTERED, cloud_install_dir=""), "AutoDL",
            previous_preset="自定义配置")
        self.assertEqual(merged["cloud_install_dir"],
                         "/root/autodl-tmp/rvc-cloud")

    def test_package_url_default_vs_manual_edit(self):
        # Not edited -> follows preset/GPU default.
        merged = cloud.apply_preset_to_fields(
            dict(self.ENTERED), "优云智算", "50 系",
            previous_preset="AutoDL", package_url_edited=False)
        self.assertTrue(merged["cloud_package_url"].endswith(
            "/RVC20260718Nvidia50x0EA.7z"))
        # Manually edited -> preserved even switching to custom.
        current = dict(
            self.ENTERED,
            cloud_package_url="https://example.com/custom.zip")
        for preset in cloud.CLOUD_PRESETS:
            merged = cloud.apply_preset_to_fields(
                current, preset, previous_preset="AutoDL",
                package_url_edited=True)
            self.assertEqual(merged["cloud_package_url"],
                             "https://example.com/custom.zip", preset)


    def test_env_pack_url_default_vs_manual_edit(self):
        # Not edited -> follows GPU default (50-series: empty).
        merged = cloud.apply_preset_to_fields(
            dict(self.ENTERED), "优云智算", "50 系",
            previous_preset="AutoDL", env_pack_url_edited=False)
        self.assertEqual(merged["cloud_env_pack_url"], "")
        # Manually edited -> preserved across presets incl. custom.
        current = dict(
            self.ENTERED,
            cloud_env_pack_url="https://example.com/my-env.tar.gz")
        for preset in cloud.CLOUD_PRESETS:
            merged = cloud.apply_preset_to_fields(
                current, preset, previous_preset="AutoDL",
                env_pack_url_edited=True)
            self.assertEqual(merged["cloud_env_pack_url"],
                             "https://example.com/my-env.tar.gz", preset)
        # Manually cleared (opt out) -> stays empty, not re-prefilled.
        merged = cloud.apply_preset_to_fields(
            dict(self.ENTERED, cloud_env_pack_url=""), "AutoDL",
            previous_preset="自定义配置", env_pack_url_edited=True)
        self.assertEqual(merged["cloud_env_pack_url"], "")


class TestEnvPackFromUrl(unittest.TestCase):
    def test_empty_means_pip_path(self):
        self.assertIsNone(cloud.env_pack_from_url(""))
        self.assertIsNone(cloud.env_pack_from_url("  "))
        self.assertIsNone(cloud.env_pack_from_url(None))

    def test_url_and_filename(self):
        pack = cloud.env_pack_from_url(cloud.ENV_PACK_URL_NORMAL)
        self.assertEqual(pack["filename"], "rvc-env-py310-cu118.tar.gz")
        pack = cloud.env_pack_from_url(
            "https://example.com/mirror/my%20env.tgz?sig=abc")
        self.assertEqual(pack["filename"], "my env.tgz")

    def test_bad_urls_rejected(self):
        for bad in ("ftp://example.com/env.tar.gz",
                    "example.com/env.tar.gz",
                    "https://example.com/env.zip",
                    "https://example.com/"):
            with self.assertRaises(cloud.CloudError, msg=bad):
                cloud.env_pack_from_url(bad)

    def test_gpu_defaults(self):
        self.assertEqual(cloud.env_pack_url_for_gpu_type("普通 Nvidia"),
                         cloud.ENV_PACK_URL_NORMAL)
        self.assertEqual(cloud.env_pack_url_for_gpu_type("50 系"), "")


class TestEnvPackExtract(unittest.TestCase):
    """Run the guarded remote extract command locally via bash."""

    def _make_pack(self, install: Path, members) -> str:
        packages = install / "packages"
        packages.mkdir(parents=True)
        archive = packages / "env.tar.gz"
        with tarfile.open(archive, "w:gz") as tf:
            for name, data, link in members:
                info = tarfile.TarInfo(name)
                if link is not None:
                    info.type = tarfile.SYMTYPE
                    info.linkname = link
                    tf.addfile(info)
                else:
                    info.size = len(data)
                    info.mode = 0o755
                    tf.addfile(info, io.BytesIO(data))
        return str(archive)

    def _run_extract(self, install: Path, archive: str):
        cmd = cloud.build_env_pack_extract_command(str(install), archive)
        return subprocess.run(["bash", "-c", cmd],
                              capture_output=True, text=True, timeout=60)

    def test_good_pack_swaps_venv_in(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "rvc-cloud"
            (install / ".venv").mkdir(parents=True)
            (install / ".venv" / "stale.txt").write_text("old")
            archive = self._make_pack(install, [
                (".venv/bin/python", b"#!/bin/sh\n", None),
                (".venv/lib/pkg.py", b"x=1\n", None),
                (".venv/bin/python3", None, "python"),
            ])
            result = self._run_extract(install, archive)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue((install / ".venv/bin/python").is_file())
            self.assertFalse((install / ".venv/stale.txt").exists())
            self.assertFalse((install / ".env-pack-tmp").exists())

    def test_traversal_pack_rejected_venv_preserved(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "rvc-cloud"
            (install / ".venv").mkdir(parents=True)
            (install / ".venv" / "keep.txt").write_text("keep")
            archive = self._make_pack(install, [
                (".venv/bin/python", b"x", None),
                ("../evil.txt", b"evil", None),
            ])
            result = self._run_extract(install, archive)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((Path(tmp) / "evil.txt").exists())
            self.assertTrue((install / ".venv/keep.txt").is_file())

    def test_member_under_symlink_rejected(self):
        with tempfile.TemporaryDirectory() as tmp:
            install = Path(tmp) / "rvc-cloud"
            archive = self._make_pack(install, [
                (".venv/bin/python", b"x", None),
                (".venv/link", None, "/tmp"),
                (".venv/link/evil.txt", b"evil", None),
            ])
            result = self._run_extract(install, archive)
            self.assertNotEqual(result.returncode, 0)
            self.assertFalse((install / ".venv").exists())

    def test_archive_outside_packages_rejected(self):
        with self.assertRaises(cloud.CloudError):
            cloud.build_env_pack_extract_command(
                "/workspace/rvc-cloud", "/etc/env.tar.gz")


class TestPackageFromUrl(unittest.TestCase):
    def test_empty_url_uses_gpu_default(self):
        self.assertEqual(
            cloud.package_from_url("", "50 系")["filename"],
            "RVC20260718Nvidia50x0EA.7z")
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
        # RVC20260718NvidiaEA.7z extracts directly to the root.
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

    def test_zip_uses_unzip_after_zipfile_validation(self):
        archive = f"{self.INSTALL}/packages/custom.zip"
        extract = f"{self.INSTALL}/rvc-package/RVC20260718NvidiaEA"
        cmd = cloud.build_extract_command(self.INSTALL, archive, extract)
        # unzip (C-speed) preferred, guarded by a zipfile validation
        # pass (zip-slip + symlink members) before it runs; python
        # extraction remains the no-unzip fallback.
        self.assertLess(cmd.index("command -v unzip"),
                        cmd.index("unzip -o -q"))
        self.assertLess(cmd.index("validate"), cmd.index("unzip -o -q"))
        self.assertIn("zip-slip", cmd)
        self.assertIn("zip symlink member", cmd)
        self.assertIn("extract", cmd)
        self.assertIn("[ $rc -le 1 ]", cmd)  # unzip warnings tolerated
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
        self.assertEqual(cloud.archive_stem("RVC20260718NvidiaEA.7z"),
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

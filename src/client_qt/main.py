"""PySide6 entry point (separate from the Tkinter client entry)."""

from __future__ import annotations

import argparse
import sys

from PySide6.QtWidgets import QApplication

from . import adapter
from .window import MainWindow


def smoke_test() -> int:
    """Build the UI offscreen, visit every page/tab, exit 0."""
    app = QApplication.instance() or QApplication(sys.argv)
    window = MainWindow()
    window.resize(1600, 1000)
    window.show()
    app.processEvents()
    for page in ("voice", "params", "cloud"):
        window.show_page(page)
        app.processEvents()
        assert window.current_page == page
    for tab in range(window.param_tabs.count()):
        window.param_tabs.setCurrentIndex(tab)
        app.processEvents()
    window.apply_preset_ui("低延迟")
    window.apply_preset_ui("自动调优")
    assert adapter.normalize_gpu_type(window.s["gpu_type"]) in adapter.GPU_TYPES
    window._gpu_type_selected("50 系")
    # Package-download hint text removed at user request (2026-12-17).
    assert window.gpu_info_label.text() == ""
    window._gpu_type_selected("普通 Nvidia")
    assert window.b.gather_config()["gpu_type"] == "普通 Nvidia"
    # Provider presets preserve entered SSH info (same contract as Tk UI).
    assert adapter.cloud_mod.CLOUD_PRESETS == ["AutoDL", "优云智算", "自定义配置"]
    window._set_field("cloud_host", "connect.example.com")
    window._set_field("cloud_port", "16190")
    window._set_field("cloud_user", "alice")
    window._set_field("cloud_password", "session-secret")
    window._set_field("cloud_key_path", "/tmp/id_ed25519")
    window._set_field("ssh_command", "ssh -p 16190 alice@connect.example.com")
    window._set_field("cloud_install_dir", "/root/autodl-tmp/rvc-cloud")
    window.s["cloud_env_pack_url"] = adapter.cloud_mod.ENV_PACK_URL_NORMAL
    window.b.env_pack_url_edited = False
    window.b.last_cloud_preset = "AutoDL"
    window.s["cloud_preset"] = "AutoDL"
    window.apply_cloud_preset_ui("优云智算")
    assert window.s["cloud_install_dir"] == "/root/rvc-cloud"
    assert window.s["cloud_package_url"].endswith("RVC20260718NvidiaEA.7z")
    assert window.s["cloud_host"] == "connect.example.com"
    assert window.s["cloud_password"] == "session-secret"
    # Articulation switch defaults OFF on first run (user opt-in).
    assert window.articulation_check.isChecked() is False
    assert window.b.current_server_config()["articulation_enabled"] is False
    # Model upload progress bar parses progress status messages.
    window.set_status("__upload_progress__:42:22.1:52.7:SuanNai.pth")
    assert window.upload_progress_bar.value() == 42
    assert not window.upload_progress_bar.isHidden()
    assert "22.1 / 52.7 MB" in window.upload_progress_label.text()
    window._hide_upload_progress()
    assert window.upload_progress_bar.isHidden()
    # Articulation switch rides CONFIG + persisted config.
    window.articulation_check.setChecked(True)
    assert window.b.current_server_config()["articulation_enabled"] is True
    assert window.b.gather_config()["articulation_enabled"] is True
    window.articulation_check.setChecked(False)
    # Deploy panel state + control lockout.
    window.show_page("cloud")
    window._deploy_start_ui()
    assert window._deploy_running
    assert "正在一键部署" in window.deploy_status_label.text()
    assert not window.cloud_deploy_button.isEnabled()
    window.apply_cloud_preset_ui("优云智算")
    assert window.s["cloud_preset"] == "优云智算"  # switch blocked, unchanged
    window.append_cloud_log("在服务器上下载魔塔包 RVC20260718NvidiaEA.7z …")
    assert "下载魔塔包" in window.deploy_status_label.text()
    assert "下载魔塔包" in window.deploy_log.toPlainText()
    window._deploy_finish_ui(True, "云端服务已部署并启动")
    assert not window._deploy_running
    assert "部署成功" in window.deploy_status_label.text()
    assert window.cloud_deploy_button.isEnabled()
    # Themes.
    for mode in ("light", "system", "dark"):
        window.apply_theme(mode)
        app.processEvents()
    params = window.b.current_params()
    assert params["f0_method"] in adapter.F0_METHODS
    window.close()
    print("SMOKE OK: Qt UI built, 3 pages + 3 param tabs switched, "
          "presets/themes/deploy panel OK")
    return 0


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(
        description="RVCLink client (PySide6 UI)")
    parser.add_argument("--smoke-test", action="store_true",
                        help="build UI offscreen, switch all pages, exit 0")
    args = parser.parse_args(argv)
    if args.smoke_test:
        return smoke_test()
    app = QApplication(sys.argv)
    app.setApplicationName("RVC Cloud")
    window = MainWindow()
    window.show()
    return app.exec()


if __name__ == "__main__":
    raise SystemExit(main())

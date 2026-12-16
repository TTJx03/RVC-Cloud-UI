"""Auto-tunnel / friendly-connection-error tests.

Covers the 2026-12-15 real-device report: service running on the
cloud's 127.0.0.1:8765, client test-connection -> WinError 10061
because the SSH tunnel was never established.  No network/SSH: pure
helpers plus a mocked SSH client for fetch_token.
"""

import errno
import io
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "src"))

from client import cloud
from client.protocol_client import ClientError


def _win_refused() -> OSError:
    exc = OSError(10061, "由于目标计算机积极拒绝, 无法连接。")
    exc.winerror = 10061  # type: ignore[attr-defined]
    return exc


class TestLoopbackAndNeedsTunnel(unittest.TestCase):
    def test_loopback_hosts(self):
        for host in ("127.0.0.1", "127.0.0.2", "127.1.2.3", "localhost",
                     "LOCALHOST", "::1", "[::1]"):
            self.assertTrue(cloud.is_loopback_host(host), host)

    def test_non_loopback_hosts(self):
        for host in ("192.168.1.10", "10.0.0.1", "example.com",
                     "connect.cqa1.seetacloud.com", "", None, "0.0.0.0"):
            self.assertFalse(cloud.is_loopback_host(host), repr(host))

    def test_needs_tunnel(self):
        self.assertTrue(cloud.needs_tunnel("127.0.0.1", False))
        self.assertFalse(cloud.needs_tunnel("127.0.0.1", True))
        self.assertFalse(cloud.needs_tunnel("192.168.1.10", False))
        self.assertFalse(cloud.needs_tunnel("example.com", True))


class TestConnectionRefused(unittest.TestCase):
    def test_plain_refused(self):
        self.assertTrue(cloud.is_connection_refused(
            ConnectionRefusedError(errno.ECONNREFUSED, "refused")))

    def test_windows_10061(self):
        self.assertTrue(cloud.is_connection_refused(_win_refused()))

    def test_wrapped_in_client_error(self):
        # protocol_client raises ClientError(...) from OSError.
        try:
            raise ClientError("无法连接 127.0.0.1:8765: [WinError 10061]") \
                from _win_refused()
        except ClientError as exc:
            self.assertTrue(cloud.is_connection_refused(exc))

    def test_other_errors_are_not_refused(self):
        self.assertFalse(cloud.is_connection_refused(
            TimeoutError(errno.ETIMEDOUT, "timed out")))
        self.assertFalse(cloud.is_connection_refused(
            OSError(errno.EHOSTUNREACH, "no route")))
        self.assertFalse(cloud.is_connection_refused(
            ClientError("等待 READY 超时 (8s)")))


class TestFriendlyConnectionError(unittest.TestCase):
    def test_loopback_refused_no_tunnel_explains_tunnel(self):
        msg = cloud.friendly_connection_error(
            "127.0.0.1", 8765, _win_refused(), tunnel_active=False)
        self.assertIn("SSH 隧道尚未建立", msg)
        self.assertIn("一键建立隧道", msg)
        self.assertIn("127.0.0.1:8765", msg)
        # Original error kept as detail, not the headline.
        self.assertIn("原始错误", msg)
        self.assertFalse(msg.startswith("[WinError 10061]"))
        self.assertNotEqual(msg.strip(), str(_win_refused()))

    def test_loopback_refused_tunnel_active_points_at_service(self):
        msg = cloud.friendly_connection_error(
            "127.0.0.1", 8765, ConnectionRefusedError(111, "refused"),
            tunnel_active=True)
        self.assertIn("隧道已建立", msg)
        self.assertIn("刷新状态", msg)

    def test_remote_refused(self):
        msg = cloud.friendly_connection_error(
            "192.168.1.10", 8765, ConnectionRefusedError(111, "refused"),
            tunnel_active=False)
        self.assertIn("192.168.1.10:8765", msg)
        self.assertNotIn("隧道尚未建立", msg)

    def test_other_error_keeps_detail(self):
        msg = cloud.friendly_connection_error(
            "127.0.0.1", 8765, TimeoutError("timed out"),
            tunnel_active=False)
        self.assertIn("无法连接 127.0.0.1:8765", msg)
        self.assertIn("timed out", msg)


class TestNestedRealPackageRoot(unittest.TestCase):
    def test_exact_modelscope_nested_layout_inner_wins(self):
        # Verified live layout of RVC20260723Nvidia.7z after extraction
        # into <install>/rvc-package/RVC20260723Nvidia/.
        base = ("/root/autodl-tmp/rvc-cloud/rvc-package"
                "/RVC20260723Nvidia/RVC20260723Nvidia")
        inner = f"{base}/RVC20260718Nvidia"
        paths = [
            base,
            f"{inner}",
            f"{inner}/webui.py",
            f"{inner}/realtime_gui.py",
            f"{inner}/infer",
            f"{inner}/infer/rtrvc.py",
            f"{inner}/configs",
            f"{inner}/configs/config.py",
            f"{inner}/assets",
            f"{inner}/assets/weights/guanguanV1.pth",
            f"{inner}/assets/indices/guanguanV1.index",
            f"{inner}/tools",
            f"{inner}/requirments_cu118_py312.txt",
            # Stray markers outside the real root must not win.
            f"{base}/tools",
            f"{base}/README.md",
        ]
        self.assertEqual(cloud.find_rvc_root(paths), inner)

    def test_webui_only_tree_qualifies(self):
        self.assertEqual(
            cloud.find_rvc_root(["/pkg/RVC/webui.py"]),
            "/pkg/RVC")


class _FakeSFTPFile(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, *exc):
        self.close()
        return False


def _mock_ssh_client(token_bytes=b"tok-abc\n", open_error=None):
    sftp = mock.Mock()
    if open_error is not None:
        sftp.open.side_effect = open_error
    else:
        sftp.open.return_value = _FakeSFTPFile(token_bytes)
    client = mock.Mock()
    client.open_sftp.return_value = sftp
    return client, sftp


class TestFetchToken(unittest.TestCase):
    INSTALL = "/root/autodl-tmp/rvc-cloud"

    def test_reads_token_txt_via_sftp(self):
        client, sftp = _mock_ssh_client()
        token = cloud._fetch_token_on_client(client, self.INSTALL)
        self.assertEqual(token, "tok-abc")
        sftp.open.assert_called_once_with(
            f"{self.INSTALL}/token.txt", "r")
        sftp.close.assert_called_once()

    def test_install_dir_validated_before_any_sftp(self):
        client, sftp = _mock_ssh_client()
        for bad in ("/", "/etc", "relative/path", "/root/../etc"):
            with self.assertRaises(cloud.CloudError, msg=bad):
                cloud._fetch_token_on_client(client, bad)
        sftp.open.assert_not_called()

    def test_missing_token_file_is_cloud_error_without_token(self):
        client, _sftp = _mock_ssh_client(
            open_error=OSError("No such file"))
        with self.assertRaises(cloud.CloudError) as ctx:
            cloud._fetch_token_on_client(client, self.INSTALL)
        self.assertIn("token.txt", str(ctx.exception))

    def test_empty_token_file_is_cloud_error(self):
        client, _sftp = _mock_ssh_client(token_bytes=b"  \n")
        with self.assertRaises(cloud.CloudError):
            cloud._fetch_token_on_client(client, self.INSTALL)

    def test_fetch_token_connects_and_closes(self):
        client, _sftp = _mock_ssh_client()
        with mock.patch.object(cloud, "ssh_connect",
                               return_value=client) as connect:
            token = cloud.fetch_token(
                self.INSTALL, host="h.example", port=2222,
                user="root", password="pw")
        self.assertEqual(token, "tok-abc")
        connect.assert_called_once_with(
            host="h.example", port=2222, user="root", password="pw")
        client.close.assert_called_once()

    def test_fetch_token_rejects_bad_install_dir_before_connect(self):
        with mock.patch.object(cloud, "ssh_connect") as connect:
            with self.assertRaises(cloud.CloudError):
                cloud.fetch_token("/etc", host="h.example")
        connect.assert_not_called()


class TestSSHMissingInfo(unittest.TestCase):
    """Pure decision logic behind the missing-SSH-info dialog."""

    def test_complete(self):
        from client.app import RVCLinkApp
        self.assertEqual(RVCLinkApp._ssh_missing(
            {"host": "h", "password": "pw", "key_path": ""}), "")
        self.assertEqual(RVCLinkApp._ssh_missing(
            {"host": "h", "password": "", "key_path": "~/.ssh/id"}), "")

    def test_missing_host_and_credentials(self):
        from client.app import RVCLinkApp
        msg = RVCLinkApp._ssh_missing(
            {"host": "", "password": "", "key_path": ""})
        self.assertIn("SSH 地址", msg)
        self.assertIn("登录指令", msg)
        self.assertIn("密码或私钥路径", msg)

    def test_missing_credentials_only(self):
        from client.app import RVCLinkApp
        msg = RVCLinkApp._ssh_missing(
            {"host": "h", "password": "", "key_path": ""})
        self.assertNotIn("SSH 地址", msg)
        self.assertIn("密码", msg)


if __name__ == "__main__":
    unittest.main()

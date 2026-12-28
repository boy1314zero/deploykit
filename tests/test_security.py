"""安全相关测试：GUI Host 请求头校验、远端临时文件权限（0600）。"""

import http.client
import os
import sys
import threading
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.deployers.docker import DockerDeployer
from deploykit.gui.security import host_allowed
from deploykit.gui_server import AppState, GUIServer, Handler
from deploykit.ssh import CommandResult, SSHSession


class TestHostAllowed(unittest.TestCase):
    def test_loopback_always_allowed(self):
        for host in (
            "127.0.0.1",
            "127.0.0.1:8765",
            "localhost",
            "localhost:8765",
            "LOCALHOST:8765",
            "[::1]",
            "[::1]:8765",
            "localhost.",
        ):
            self.assertTrue(host_allowed(host, "127.0.0.1"), host)
            self.assertTrue(host_allowed(host, "192.168.1.10"), host)

    def test_external_domain_and_malformed_rejected(self):
        for host in (
            "evil.com",
            "evil.com:8765",
            "127.0.0.1.evil.com",
            "localhost.evil.com:8765",
            "",
            "   ",
            "127.0.0.1:abc",
            "127.0.0.1:",
            "a:b:c",
            "[::1",
            "[::1]x",
        ):
            self.assertFalse(host_allowed(host, "127.0.0.1"), host)

    def test_specific_bind_host(self):
        self.assertTrue(host_allowed("192.168.1.10:8765", "192.168.1.10"))
        self.assertFalse(host_allowed("192.168.1.11:8765", "192.168.1.10"))
        self.assertFalse(host_allowed("evil.com:8765", "192.168.1.10"))

    def test_wildcard_bind_allows_ip_literals_only(self):
        for bind in ("0.0.0.0", "::", ""):
            self.assertTrue(host_allowed("10.0.0.5:8765", bind), bind)
            self.assertTrue(host_allowed("localhost:8765", bind), bind)
            self.assertFalse(host_allowed("evil.com:8765", bind), bind)
            self.assertFalse(host_allowed("0.0.0.0:8765", bind), bind)


class TestGuiHostHeader(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.state = AppState()
        cls.httpd = GUIServer(("127.0.0.1", 0), Handler)
        cls.httpd.state = cls.state
        cls.httpd.token = "test-token-123"
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.state.disconnect()
        cls.httpd.shutdown()
        cls.httpd.server_close()

    def raw(self, method, path, headers=None, body=None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.request(method, path, body=body, headers=headers or {})
            resp = conn.getresponse()
            return resp.status, resp.read().decode("utf-8")
        finally:
            conn.close()

    def test_allows_loopback_host(self):
        code, html = self.raw("GET", "/", headers={"Host": f"127.0.0.1:{self.port}"})
        self.assertEqual(code, 200)
        self.assertIn("DeployKit", html)
        code, html = self.raw("GET", "/", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(code, 200)
        code, text = self.raw("GET", "/api/state?since=0", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(code, 200)

    def test_rejects_external_host_on_get(self):
        code, text = self.raw("GET", "/", headers={"Host": "evil.com"})
        self.assertEqual(code, 403)
        self.assertNotIn("test-token-123", text)
        self.assertIn("Host", text)
        code, text = self.raw("GET", "/api/state?since=0", headers={"Host": f"evil.com:{self.port}"})
        self.assertEqual(code, 403)
        self.assertNotIn("deployers", text)

    def test_rejects_external_host_on_post_even_with_token(self):
        body = b'{"host": "x"}'
        code, text = self.raw(
            "POST",
            "/api/connect",
            headers={
                "Host": f"evil.com:{self.port}",
                "X-Token": "test-token-123",
                "Content-Type": "application/json",
                "Content-Length": str(len(body)),
            },
            body=body,
        )
        self.assertEqual(code, 403)
        self.assertIn("Host", text)

    def test_rejects_missing_host_header(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("GET", "/", skip_host=True)
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            resp.read()
        finally:
            conn.close()

    def test_rejects_duplicate_host_header(self):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        try:
            conn.putrequest("GET", "/", skip_host=True)
            conn.putheader("Host", f"127.0.0.1:{self.port}")
            conn.putheader("Host", "evil.com")
            conn.endheaders()
            resp = conn.getresponse()
            self.assertEqual(resp.status, 403)
            resp.read()
        finally:
            conn.close()


class _FakeSFTPFile:
    def __init__(self, log):
        self.log = log

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False

    def write(self, content):
        self.log.append(("write", content))


class _FakeSFTP:
    def __init__(self, log):
        self.log = log

    def open(self, path, mode):
        self.log.append(("open", path, mode))
        return _FakeSFTPFile(self.log)

    def chmod(self, path, mode):
        self.log.append(("chmod", path, mode))

    def close(self):
        self.log.append(("close",))


class _FakeClient:
    def __init__(self, sftp):
        self.sftp = sftp

    def open_sftp(self):
        return self.sftp


class TestRemoteTempFileMode(unittest.TestCase):
    @staticmethod
    def make_session():
        s = SSHSession.__new__(SSHSession)
        s.user = "ubuntu"
        s.host = "example"
        s.port = 22
        return s

    def test_put_raw_chmods_before_writing_content(self):
        log = []
        s = self.make_session()
        s._client = _FakeClient(_FakeSFTP(log))
        s._put_raw("/tmp/deploykit_abc", "secret-content")
        self.assertEqual(log[0], ("open", "/tmp/deploykit_abc", "w"))
        self.assertEqual(log[1], ("chmod", "/tmp/deploykit_abc", 0o600))
        self.assertEqual(log[2], ("write", "secret-content"))
        self.assertEqual(log[-1], ("close",))

    def test_run_script_sudo_uses_private_temp_file(self):
        s = self.make_session()
        calls = []
        s.ensure_sudo = lambda: False
        s._put_raw = lambda path, content, mode=0o600: calls.append((path, mode, content))
        s.run = lambda *a, **k: CommandResult(0, "")
        s._exec = lambda *a, **k: CommandResult(0, "")
        res = s.run_script("echo hi", sudo=True)
        self.assertEqual(res.rc, 0)
        self.assertEqual(len(calls), 1)
        path, mode, content = calls[0]
        self.assertTrue(path.startswith("/tmp/deploykit_") and path.endswith(".sh"), path)
        self.assertEqual(mode, 0o600)
        self.assertEqual(content, "echo hi")

    def test_write_file_temp_is_private_but_target_keeps_mode(self):
        s = self.make_session()
        puts = []
        cmds = []
        s._put_raw = lambda path, content, mode=0o600: puts.append((path, mode))
        s.run = lambda cmd, **k: (cmds.append(cmd), CommandResult(0, ""))[1]
        s._exec = lambda cmd, **k: CommandResult(0, "")
        s.write_file("/etc/app/config.conf", "data", mode="0644")
        self.assertEqual(len(puts), 1)
        self.assertEqual(puts[0][1], 0o600)
        self.assertTrue(puts[0][0].startswith("/tmp/deploykit_"))
        self.assertIn("install -m 0644", cmds[0])

    def test_docker_install_script_uses_mktemp_not_fixed_tmp_path(self):
        script = DockerDeployer._install_script("", "")
        self.assertIn("mktemp /tmp/deploykit-docker.XXXXXX", script)
        self.assertIn("trap 'rm -f \"$tmp\"' EXIT", script)
        self.assertNotIn("/tmp/get-docker.sh", script)


if __name__ == "__main__":
    unittest.main()

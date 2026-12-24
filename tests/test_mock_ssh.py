"""用本地 mock SSH 服务端验证 SSHSession 的真实网络通路（密码/密钥认证、命令、脚本、流式输出、超时）。"""

import os
import shutil
import socket
import sys
import tempfile
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import paramiko

from deploykit.ssh import SSHError, SSHSession
from deploykit.system import detect_system

BASH = shutil.which("bash") or r"C:\Program Files\Git\bin\bash.exe"


class _Server(paramiko.ServerInterface):
    def __init__(self, username, password, authorized_key):
        self.username = username
        self.password = password
        self.authorized_key = authorized_key

    def check_channel_request(self, kind, chanid):
        if kind == "session":
            return paramiko.OPEN_SUCCEEDED
        return paramiko.OPEN_FAILED_ADMINISTRATIVELY_PROHIBITED

    def check_auth_password(self, username, password):
        if username == self.username and password == self.password:
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def check_auth_publickey(self, username, key):
        if username == self.username and key.get_base64() == self.authorized_key.get_base64():
            return paramiko.AUTH_SUCCESSFUL
        return paramiko.AUTH_FAILED

    def get_allowed_auths(self, username):
        return "password,publickey"

    def check_channel_exec_request(self, channel, command):
        cmd = command.decode("utf-8")
        threading.Thread(target=self._run, args=(channel, cmd), daemon=True).start()
        return True

    def _run(self, channel, cmd):
        proc = subprocess_popen(cmd)
        try:
            for line in iter(proc.stdout.readline, b""):
                if line:
                    channel.sendall(line)
            rc = proc.wait()
            channel.send_exit_status(rc)
        except Exception:
            try:
                channel.send_exit_status(1)
            except Exception:
                pass
        finally:
            try:
                channel.close()
            except Exception:
                pass


def subprocess_popen(cmd):
    import subprocess

    return subprocess.Popen(
        [BASH, "-c", cmd],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
    )


class MockSSHServer:
    def __init__(self, username="root", password="secret"):
        self.username = username
        self.password = password
        self.host_key = paramiko.RSAKey.generate(2048)
        self.user_key = paramiko.RSAKey.generate(2048)
        self.key_file = tempfile.NamedTemporaryFile(delete=False, suffix=".pem")
        self.key_file.close()
        self.user_key.write_private_key_file(self.key_file.name)
        self.sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        self.sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(5)
        self.port = self.sock.getsockname()[1]
        self._stop = False
        self._thread = threading.Thread(target=self._accept_loop, daemon=True)
        self._thread.start()

    def _accept_loop(self):
        while not self._stop:
            try:
                client, _ = self.sock.accept()
            except OSError:
                break
            threading.Thread(target=self._handle, args=(client,), daemon=True).start()

    def _handle(self, client):
        try:
            transport = paramiko.Transport(client)
            transport.add_server_key(self.host_key)
            server = _Server(self.username, self.password, self.user_key)
            transport.start_server(server=server)
            while transport.is_active():
                chan = transport.accept(timeout=1)
                if chan is None:
                    continue
        except Exception:
            pass

    def close(self):
        self._stop = True
        try:
            self.sock.close()
        except Exception:
            pass
        try:
            os.unlink(self.key_file.name)
        except Exception:
            pass


class TestMockSSH(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = MockSSHServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def _session(self, **kw):
        params = dict(host="127.0.0.1", port=self.server.port, user="root", timeout=5)
        params.update(kw)
        return SSHSession(**params)

    def test_password_auth_and_run(self):
        s = self._session(auth="password", password="secret")
        s.connect()
        try:
            res = s.run("echo hello")
            self.assertEqual(res.rc, 0)
            self.assertEqual(res.out.strip(), "hello")
            res = s.run("exit 3", check=False)
            self.assertEqual(res.rc, 3)
            with self.assertRaises(SSHError):
                s.run("echo boom >&2; exit 2")
        finally:
            s.close()

    def test_password_auth_wrong(self):
        s = self._session(auth="password", password="wrong")
        with self.assertRaises(SSHError) as cm:
            s.connect()
        self.assertIn("认证失败", str(cm.exception))

    def test_password_prompt_callback(self):
        prompted = []
        s = self._session(auth="password", prompt_password=lambda p: (prompted.append(p), "secret")[1])
        s.connect()
        try:
            self.assertEqual(s.run("echo ok").out.strip(), "ok")
            self.assertEqual(len(prompted), 1)
        finally:
            s.close()

    def test_key_auth(self):
        s = self._session(auth="key", key_path=self.server.key_file.name)
        s.connect()
        try:
            self.assertEqual(s.run("echo key-ok").out.strip(), "key-ok")
        finally:
            s.close()

    def test_missing_key_file(self):
        s = self._session(auth="key", key_path="/no/such/key")
        with self.assertRaises(SSHError) as cm:
            s.connect()
        self.assertIn("私钥文件不存在", str(cm.exception))

    def test_run_script_multiline(self):
        s = self._session(auth="password", password="secret")
        s.connect()
        try:
            script = "set -e\nA=1\nB=2\necho $((A+B))\necho line2\n"
            res = s.run_script(script)
            self.assertEqual(res.out.strip().splitlines(), ["3", "line2"])
            with self.assertRaises(SSHError):
                s.run_script("set -e\nexit 5\n")
        finally:
            s.close()

    def test_streaming_output(self):
        chunks = []
        s = self._session(auth="password", password="secret", on_output=chunks.append)
        s.connect()
        try:
            s.run("echo streamed")
            self.assertIn("streamed", "".join(chunks))
            chunks.clear()
            s.run("echo hidden", quiet=True)
            self.assertEqual("".join(chunks), "")
        finally:
            s.close()

    def test_timeout(self):
        s = self._session(auth="password", password="secret")
        s.connect()
        try:
            t0 = time.time()
            with self.assertRaises(SSHError) as cm:
                s.run("sleep 5", timeout=1)
            self.assertIn("超时", str(cm.exception))
            self.assertLess(time.time() - t0, 4)
        finally:
            s.close()

    def test_detect_system(self):
        s = self._session(auth="password", password="secret")
        s.connect()
        try:
            info = detect_system(s)
            self.assertTrue(info.hostname)
            self.assertTrue(info.arch)
            self.assertIn(info.family, ("debian", "rhel", "suse", "unknown"))
        finally:
            s.close()

    def test_connection_refused(self):
        # 找一个未监听的端口
        sock = socket.socket()
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        sock.close()
        s = SSHSession(host="127.0.0.1", port=port, user="root", auth="password", password="x", timeout=2)
        with self.assertRaises(SSHError) as cm:
            s.connect()
        self.assertIn("连接", str(cm.exception))


if __name__ == "__main__":
    unittest.main(verbosity=2)

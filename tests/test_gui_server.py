"""GUI 服务端 API 端到端测试：本地起 mock SSH 服务端 + 真实 HTTP 请求。"""

import json
import os
import re
import shutil
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.gui_server import AppState, GUIServer, Handler
from tests.test_mock_ssh import MockSSHServer


class TestGuiServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ssh = MockSSHServer()
        cls.state = AppState()
        cls.httpd = GUIServer(("127.0.0.1", 0), Handler)
        cls.httpd.state = cls.state
        cls.httpd.token = "test-token-123"
        cls.port = cls.httpd.server_address[1]
        cls.base = f"http://127.0.0.1:{cls.port}"
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls):
        cls.state.disconnect()
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.ssh.close()

    # ------------------------------------------------------------------ helpers
    def request(self, method, path, body=None, token=None):
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self.base + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if token:
            req.add_header("X-Token", token)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return resp.status, resp.read().decode("utf-8")
        except urllib.error.HTTPError as e:
            return e.code, e.read().decode("utf-8")

    def get_state(self, since=0):
        code, text = self.request("GET", f"/api/state?since={since}")
        self.assertEqual(code, 200)
        return json.loads(text)

    def post(self, path, body=None, token="test-token-123"):
        code, text = self.request("POST", path, body if body is not None else {}, token=token)
        return code, json.loads(text)

    def wait_job(self, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.get_state()
            job = st["job"]
            if job and not job["running"]:
                return job, st
            time.sleep(0.15)
        self.fail("任务超时未完成")

    # ------------------------------------------------------------------ cases
    def test_01_index_serves_html_with_token(self):
        code, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("DeployKit", html)
        self.assertNotIn("__TOKEN__", html)
        m = re.search(r'const TOKEN = "([^"]+)"', html)
        self.assertEqual(m.group(1), "test-token-123")
        self.assertNotIn("__BUILD__", html)
        m = re.search(r'const SERVER_BUILD = Number\("(\d+)"\)', html)
        self.assertIsNotNone(m)

    def test_02_state_initial(self):
        st = self.get_state()
        self.assertFalse(st["connected"])
        self.assertIsNone(st["system"])
        ids = [d["id"] for d in st["deployers"]]
        self.assertIn("docker", ids)
        self.assertIn("nginx", ids)
        self.assertTrue(all(d["version"] is None for d in st["deployers"]))
        self.assertTrue(all(d["installed"] is False and d["running"] is None for d in st["deployers"]))
        for d in st["deployers"]:
            self.assertIsInstance(d["versions"], list)
            self.assertIn("default_version", d)
        node = next(d for d in st["deployers"] if d["id"] == "nodejs")
        self.assertEqual(node["default_version"], "24")
        self.assertEqual(len(st["auditors"]), 3)
        self.assertIn("log_seq", st)
        self.assertIsInstance(st["server_build"], int)
        self.assertGreater(st["server_build"], 0)

    def test_03_post_requires_token(self):
        code, data = self.post("/api/connect", {"host": "x"}, token="wrong")
        self.assertEqual(code, 403)
        self.assertFalse(data["ok"])
        code, _ = self.request("POST", "/api/connect", {}, token=None)
        self.assertEqual(code, 403)

    def test_04_job_requires_connection(self):
        code, data = self.post("/api/audit")
        self.assertEqual(code, 200)
        self.assertFalse(data["ok"])
        self.assertIn("尚未连接", data["error"])

    def test_05_connect_wrong_password(self):
        code, data = self.post(
            "/api/connect",
            {"host": "127.0.0.1", "port": self.ssh.port, "user": "root", "auth": "password", "password": "bad"},
        )
        self.assertEqual(code, 200)
        self.assertFalse(data["ok"])
        self.assertIn("认证失败", data["error"])
        self.assertFalse(self.get_state()["connected"])

    def test_06_connect_missing_password(self):
        code, data = self.post(
            "/api/connect",
            {"host": "127.0.0.1", "port": self.ssh.port, "user": "root", "auth": "password"},
        )
        self.assertFalse(data["ok"])
        self.assertIn("密码", data["error"])

    def test_07_connect_and_state(self):
        code, data = self.post(
            "/api/connect",
            {"host": "127.0.0.1", "port": self.ssh.port, "user": "root", "auth": "password", "password": "secret"},
        )
        self.assertTrue(data["ok"], data)
        st = self.get_state()
        self.assertTrue(st["connected"])
        self.assertEqual(st["target"], f"root@127.0.0.1:{self.ssh.port}")
        self.assertTrue(st["system"]["hostname"])
        self.assertEqual(st["system"]["arch"], st["system"]["arch"])  # 字段存在
        # 探测已安装环境（mock 环境里 Python / Node 来自本机 PATH；无 Python 环境跳过该断言）
        vers = {d["id"]: d["version"] for d in st["deployers"]}
        if shutil.which("python3") or shutil.which("node"):
            self.assertTrue(any(v for v in vers.values()), vers)
        for d in st["deployers"]:
            self.assertIn("installed", d)
            self.assertIn("running", d)
        # 日志里有连接成功记录与环境盘点摘要
        self.assertTrue(any("SSH 连接成功" in l["text"] for l in st["logs"]))
        self.assertTrue(any("环境检测" in l["text"] for l in st["logs"]), [l["text"] for l in st["logs"]])

    def test_08_audit_job(self):
        code, data = self.post("/api/audit")
        self.assertTrue(data["ok"], data)
        job, st = self.wait_job()
        self.assertEqual(job["kind"], "audit")
        self.assertIsNone(job["error"])
        self.assertIsNotNone(st["audit"])
        levels = {f["level"] for f in st["audit"]["findings"]}
        self.assertTrue(levels.issubset({"PASS", "WARN", "FAIL", "INFO"}))
        self.assertGreaterEqual(sum(st["audit"]["counts"].values()), 3)
        # 复查过程中写入日志
        self.assertTrue(any("复查完成" in l["text"] for l in st["logs"]))

    def test_09_incremental_logs(self):
        st = self.get_state()
        seq = st["log_seq"]
        code, data = self.post("/api/audit")
        self.assertTrue(data["ok"])
        self.wait_job()
        st2 = self.get_state(since=seq)
        self.assertTrue(all(l["seq"] > seq for l in st2["logs"]))
        self.assertGreaterEqual(st2["log_seq"], seq)

    def test_10_harden_requires_choice(self):
        code, data = self.post("/api/harden", {"firewall": False, "ssh": False})
        self.assertFalse(data["ok"])
        self.assertIn("未选择", data["error"])

    def test_11_deploy_unknown_env(self):
        code, data = self.post("/api/deploy", {"ids": ["nope"]})
        self.assertFalse(data["ok"])
        self.assertIn("未知部署项", data["error"])

    def test_12_deploy_requires_selection(self):
        code, data = self.post("/api/deploy", {"ids": []})
        self.assertFalse(data["ok"])
        self.assertIn("勾选", data["error"])

    def test_13_profile_delete_unknown(self):
        code, data = self.post("/api/profile/delete", {"name": "not-exist-xyz"})
        self.assertFalse(data["ok"])

    def test_14_disconnect(self):
        code, data = self.post("/api/disconnect")
        self.assertTrue(data["ok"])
        st = self.get_state()
        self.assertFalse(st["connected"])
        self.assertIsNone(st["audit"])
        # 断开后任务不可执行
        code, data = self.post("/api/audit")
        self.assertFalse(data["ok"])

    def test_15_not_found(self):
        code, _ = self.request("GET", "/api/nope")
        self.assertEqual(code, 404)
        code, text = self.request("POST", "/api/nope", {}, token="test-token-123")
        self.assertEqual(code, 404)
        # 旧版服务端缺少接口时给出“请重启”提示，而不是裸 not found
        self.assertIn("重新启动 DeployKit GUI", text)

    def test_22_stale_server_hint(self):
        from deploykit.gui_server import SERVER_BUILD

        code, html = self.request("GET", "/")
        self.assertIn('id="staleBar"', html)
        self.assertIn("server_build", html)
        self.assertIn(f'Number("{SERVER_BUILD}")', html)
        st = self.get_state()
        self.assertEqual(st["server_build"], SERVER_BUILD)

    def test_23_host_stats_sampler(self):
        from deploykit.system import ResourceStats

        st = self.get_state()
        self.assertIn("stats", st)
        self.assertIn("stats_error", st)
        self.assertIn("stats_at", st)
        if not st["connected"]:
            code, data = self.post(
                "/api/connect",
                {"host": "127.0.0.1", "port": self.ssh.port, "user": "root", "auth": "password", "password": "secret"},
            )
            self.assertTrue(data["ok"], data)

        fake = ResourceStats(
            mem_total_kb=8 * 1024 * 1024,
            mem_available_kb=5 * 1024 * 1024,
            swap_total_kb=2 * 1024 * 1024,
            swap_free_kb=1536 * 1024,
            disk_total_kb=40 * 1024 * 1024,
            disk_used_kb=12 * 1024 * 1024,
            disk_avail_kb=28 * 1024 * 1024,
            disk_mount="/",
        )
        self.state.stats_interval = 0.2
        with patch("deploykit.gui_server.collect_resources", return_value=fake) as m:
            # 重新连接以启动新的采样线程（采样间隔在启动时读取）
            code, data = self.post(
                "/api/connect",
                {"host": "127.0.0.1", "port": self.ssh.port, "user": "root", "auth": "password", "password": "secret"},
            )
            self.assertTrue(data["ok"], data)
            deadline = time.time() + 5
            st = None
            while time.time() < deadline:
                st = self.get_state()
                if st["stats"]:
                    break
                time.sleep(0.05)
            self.assertGreaterEqual(m.call_count, 1)
        self.assertIsNotNone(st["stats"], st.get("stats_error"))
        s = st["stats"]
        self.assertEqual(s["mem_total_kb"], 8 * 1024 * 1024)
        self.assertEqual(s["mem_used_kb"], 3 * 1024 * 1024)
        self.assertAlmostEqual(s["mem_percent"], 37.5)
        self.assertEqual(s["swap_used_kb"], 512 * 1024)
        self.assertAlmostEqual(s["disk_percent"], 30.0)
        self.assertEqual(s["disk_mount"], "/")
        self.assertIsNone(st["stats_error"])
        self.assertGreater(st["stats_at"], 0)
        # 断开后清空资源数据并停止采样
        code, data = self.post("/api/disconnect")
        self.assertTrue(data["ok"])
        st = self.get_state()
        self.assertIsNone(st["stats"])
        self.assertEqual(st["stats_at"], 0)

    def test_24_index_has_resource_bars(self):
        code, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("运行内存", html)
        self.assertIn("res-bar", html)
        self.assertIn("fmtKb", html)
        self.assertIn("CPU 负载", html)
        self.assertIn("运行时长", html)
        self.assertIn("fmtUptime", html)
        self.assertIn("cpuCell", html)

    def test_25_sync_time_endpoint(self):
        from deploykit.timesync import TimeSyncResult

        code, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn('id="timeSyncBtn"', html)
        self.assertIn("/api/sync-time", html)
        self.assertIn('id="timeHwclock"', html)

        # 未连接时拒绝
        code, data = self.post("/api/sync-time")
        self.assertFalse(data["ok"])
        self.assertIn("尚未连接", data["error"])

        code, data = self.post(
            "/api/connect",
            {"host": "127.0.0.1", "port": self.ssh.port, "user": "root", "auth": "password", "password": "secret"},
        )
        self.assertTrue(data["ok"], data)
        fake = TimeSyncResult(
            target_epoch=1800000000, before_epoch=1800000120, after_epoch=1800000000,
            drift_before=120, drift_after=0, timezone="UTC", changed=True,
            hwclock="已写入硬件时钟（hwclock --systohc）",
            ntp="未检测到运行中的 NTP 服务（本次为手动校时）",
        )
        with patch("deploykit.gui_server.sync_server_time", return_value=fake) as m:
            code, data = self.post("/api/sync-time")
            self.assertTrue(data["ok"], data)
            job, st = self.wait_job()
            self.assertEqual(m.call_count, 1)
            self.assertTrue(m.call_args.kwargs.get("write_hwclock"))
            # 取消勾选硬件时钟
            code, data = self.post("/api/sync-time", {"hwclock": False})
            self.assertTrue(data["ok"], data)
            job, st = self.wait_job()
            self.assertEqual(m.call_count, 2)
            self.assertIs(m.call_args.kwargs.get("write_hwclock"), False)
        self.assertEqual(job["kind"], "timesync")
        self.assertIsNone(job["error"])
        self.assertTrue(job["result"]["changed"])
        self.assertEqual(job["result"]["drift_before"], 120)
        self.assertTrue(any("服务器时间已同步" in l["text"] for l in st["logs"]))

    def test_16_deploy_rejects_invalid_version(self):
        code, data = self.post("/api/deploy", {"ids": ["docker"], "versions": {"docker": "99"}})
        self.assertEqual(code, 200)
        self.assertFalse(data["ok"])
        self.assertIn("不支持的版本", data["error"])
        code, data = self.post("/api/deploy", {"ids": ["redis"], "versions": {"redis": "7"}})
        self.assertFalse(data["ok"])
        self.assertIn("不支持指定版本", data["error"])
        code, data = self.post("/api/deploy", {"ids": ["docker"], "versions": {"nope": "1"}})
        self.assertFalse(data["ok"])
        self.assertIn("未知部署项", data["error"])

    def test_17_index_has_version_select(self):
        code, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("ver-select", html)
        self.assertNotIn('id="nodeMajor"', html)

    def test_18_index_has_container_panel(self):
        code, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn("Docker 容器管理", html)
        self.assertIn("ctrList", html)
        self.assertIn("/api/containers/deploy", html)

    def test_19_container_endpoints_validation(self):
        code, data = self.post("/api/containers/deploy", {"name": "bad name", "image": "nginx"})
        self.assertFalse(data["ok"])
        self.assertIn("容器名", data["error"])
        code, data = self.post("/api/containers/upgrade", {"name": "web", "image": "--bad"})
        self.assertFalse(data["ok"])
        code, data = self.post("/api/containers/action", {"name": "web", "action": "killall"})
        self.assertFalse(data["ok"])
        self.assertIn("不支持的容器操作", data["error"])
        code, data = self.post("/api/containers/logs", {"name": "web"})
        self.assertFalse(data["ok"])
        self.assertIn("尚未连接", data["error"])
        code, data = self.post("/api/containers/refresh")
        self.assertFalse(data["ok"])
        self.assertIn("尚未连接", data["error"])

    def test_20_index_has_pick_key_button(self):
        code, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        self.assertIn('id="pickKeyBtn"', html)
        self.assertIn("/api/pick-key", html)

    def test_21_pick_key_endpoint(self):
        # 项目目录内的密钥转成相对路径
        from deploykit.config import PROJECT_ROOT

        key_in_project = str(PROJECT_ROOT / "keys" / "id_ed25519")
        with patch("deploykit.gui_server.pick_file", return_value=key_in_project) as m:
            code, data = self.post("/api/pick-key", {"current": ""})
        self.assertTrue(data["ok"])
        self.assertEqual(data["path"], "keys/id_ed25519")
        self.assertEqual(m.call_args.kwargs.get("title"), "选择 SSH 私钥")

        # 项目外路径原样返回
        external = r"C:\Users\test\.ssh\id_rsa"
        with patch("deploykit.gui_server.pick_file", return_value=external):
            code, data = self.post("/api/pick-key", {"current": ""})
        self.assertTrue(data["ok"])
        self.assertEqual(data["path"], external)

        # 取消选择
        with patch("deploykit.gui_server.pick_file", return_value=None):
            code, data = self.post("/api/pick-key", {})
        self.assertTrue(data["ok"])
        self.assertEqual(data["path"], "")
        self.assertTrue(data.get("cancelled"))

        # 无图形环境报错
        with patch("deploykit.gui_server.pick_file", side_effect=RuntimeError("没有图形环境")):
            code, data = self.post("/api/pick-key", {})
        self.assertFalse(data["ok"])
        self.assertIn("没有图形环境", data["error"])

        # 缺少令牌被拒绝
        code, _ = self.request("POST", "/api/pick-key", {}, token=None)
        self.assertEqual(code, 403)


if __name__ == "__main__":
    unittest.main(verbosity=2)

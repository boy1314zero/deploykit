"""GUI 新增能力测试：取消任务、批量主机、多容器操作（真实 HTTP + mock SSH / 替身上下文）。"""

import json
import os
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.core import DeployOutcome
from deploykit.deployers import DeployContext
from deploykit.gui_server import AppState, GUIServer, Handler
from deploykit.ssh import SSHCancelled
from deploykit.system import SystemInfo
from tests.test_mock_ssh import MockSSHServer
from tests.test_parsers import FakeSSH

SYSTEM = SystemInfo("h", "Ubuntu 22.04", "ubuntu", "22.04", "debian", "apt", "systemd", "x86_64", "5.15")


class TestGuiNewFeatures(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.ssh = MockSSHServer()

    @classmethod
    def tearDownClass(cls):
        cls.ssh.close()

    def setUp(self):
        self.state = AppState()
        self.httpd = GUIServer(("127.0.0.1", 0), Handler)
        self.httpd.state = self.state
        self.httpd.token = "tok"
        self.base = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.addCleanup(self._teardown)

    def _teardown(self):
        try:
            self.state.disconnect()
        except Exception:
            pass
        self.httpd.shutdown()
        self.httpd.server_close()

    # ------------------------------------------------------------------ helpers
    def request(self, method, path, body=None, token="tok"):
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

    def post(self, path, body=None):
        code, text = self.request("POST", path, body if body is not None else {})
        return code, json.loads(text)

    def wait_job(self, timeout=30):
        deadline = time.time() + timeout
        while time.time() < deadline:
            st = self.get_state()
            job = st["job"]
            if job and not job["running"]:
                return job, st
            time.sleep(0.1)
        self.fail("任务超时未完成")

    def conn_params(self):
        return {
            "host": "127.0.0.1",
            "port": self.ssh.port,
            "user": "root",
            "auth": "password",
            "password": "secret",
        }

    def ensure_connected(self):
        code, data = self.post("/api/connect", self.conn_params())
        self.assertTrue(data["ok"], data)

    def fake_ctx(self):
        class DummySession:
            target = "root@fake:22"

            def clear_cancel(self):
                pass

            def cancel(self):
                pass

            def close(self):
                pass

        old = (self.state.session, self.state.ctx)
        self.state.session = DummySession()
        self.state.ctx = DeployContext(ssh=FakeSSH({}), system=SYSTEM, options={}, log=lambda *_: None)

        def restore():
            self.state.session, self.state.ctx = old

        self.addCleanup(restore)

    # ------------------------------------------------------------------ 前端静态检查
    def test_01_index_has_new_ui(self):
        code, html = self.request("GET", "/")
        self.assertEqual(code, 200)
        for token in (
            'id="cancelBtn"',
            "/api/cancel",
            'id="batchTargets"',
            'id="batchCard"',
            "/api/batch",
            "renderBatch",
            'id="ctrBulkMode"',
            'id="ctrBulkBar"',
            'id="ctrSelectAll"',
            "/api/containers/deploy-bulk",
            "onContainerBulk",
            "rolled_back",
            "onBatch",
            "updateCtrBulkUI",
        ):
            self.assertIn(token, html, token)

    # ------------------------------------------------------------------ 取消
    def test_02_cancel_without_job(self):
        code, data = self.post("/api/cancel")
        self.assertFalse(data["ok"])
        self.assertIn("没有正在执行的任务", data["error"])

    def test_03_cancel_requires_token(self):
        code, _ = self.request("POST", "/api/cancel", {}, token=None)
        self.assertEqual(code, 403)

    # ------------------------------------------------------------------ 批量校验
    def test_04_batch_validation(self):
        code, data = self.post("/api/batch", {"action": "nope", "targets": "1.2.3.4"})
        self.assertFalse(data["ok"])
        self.assertIn("不支持的批量操作", data["error"])

        code, data = self.post("/api/batch", {"action": "detect", "targets": ""})
        self.assertFalse(data["ok"])
        self.assertIn("主机清单为空", data["error"])

        code, data = self.post("/api/batch", {"action": "detect", "targets": "bad_host!"})
        self.assertFalse(data["ok"])
        self.assertIn("主机名不合法", data["error"])

        code, data = self.post("/api/batch", {"action": "deploy", "targets": "1.2.3.4"})
        self.assertFalse(data["ok"])
        self.assertIn("请先勾选要部署的环境", data["error"])

        code, data = self.post("/api/batch", {"action": "deploy", "targets": "1.2.3.4", "ids": ["nope"]})
        self.assertFalse(data["ok"])
        self.assertIn("未知部署项", data["error"])

        code, data = self.post("/api/batch", {"action": "deploy", "targets": "1.2.3.4", "ids": ["docker"], "versions": {"docker": "99"}})
        self.assertFalse(data["ok"])
        self.assertIn("不支持的版本", data["error"])

        code, data = self.post("/api/batch", {"action": "deploy", "targets": "1.2.3.4", "ids": ["redis"], "versions": {"redis": "7"}})
        self.assertFalse(data["ok"])
        self.assertIn("不支持指定版本", data["error"])
        self.assertIsNone(self.get_state()["job"])

    # ------------------------------------------------------------------ 批量执行
    def test_05_batch_detect_real_ssh(self):
        params = self.conn_params()
        params.update({"action": "detect", "targets": f"127.0.0.1:{self.ssh.port}\n# 注释\n"})
        code, data = self.post("/api/batch", params)
        self.assertTrue(data["ok"], data)
        job, st = self.wait_job()
        self.assertEqual(job["kind"], "batch")
        self.assertIsNone(job["error"], job)
        res = job["result"]
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["ok_count"], 1)
        self.assertFalse(res["cancelled"])
        item = res["items"][0]
        self.assertTrue(item["ok"])
        self.assertEqual(item["target"], f"root@127.0.0.1:{self.ssh.port}")
        self.assertIn("|", item["detail"])
        self.assertIn("os_name", item["system"])
        # 状态快照里带 batch 结果
        self.assertIsNotNone(st["batch"])
        self.assertFalse(st["batch"]["running"])
        self.assertEqual(st["batch"]["action"], "detect")
        self.assertEqual(len(st["batch"]["items"]), 1)
        # 日志带主机前缀
        self.assertTrue(any(f"[root@127.0.0.1:{self.ssh.port}] SSH 连接成功" in l["text"] for l in st["logs"]))

    def test_06_batch_partial_failure_does_not_stop_others(self):
        params = self.conn_params()
        params.update(
            {
                "action": "detect",
                "targets": f"127.0.0.1:1\n127.0.0.1:{self.ssh.port}",
            }
        )
        code, data = self.post("/api/batch", params)
        self.assertTrue(data["ok"], data)
        job, _ = self.wait_job()
        res = job["result"]
        self.assertEqual(res["total"], 2)
        self.assertEqual(res["ok_count"], 1)
        self.assertFalse(res["items"][0]["ok"])
        self.assertTrue(res["items"][0]["error"])
        self.assertTrue(res["items"][1]["ok"])

    def test_07_batch_audit(self):
        params = self.conn_params()
        params.update({"action": "audit", "targets": f"127.0.0.1:{self.ssh.port}"})
        code, data = self.post("/api/batch", params)
        self.assertTrue(data["ok"], data)
        job, _ = self.wait_job()
        item = job["result"]["items"][0]
        self.assertIn("counts", item)
        self.assertIn("findings", item)
        self.assertIn("通过", item["detail"])
        self.assertIn("PASS", item["counts"])

    def test_08_batch_deploy_uses_options_and_reports_rollback(self):
        params = self.conn_params()
        params.update(
            {
                "action": "deploy",
                "targets": f"127.0.0.1:{self.ssh.port}",
                "ids": ["docker"],
                "versions": {"docker": "27"},
                "mirror": "cn",
                "node_major": "22",
            }
        )
        calls = []

        def fake_run(ctx, ids, notify=None):
            calls.append((ids, dict(ctx.options)))
            return [DeployOutcome("docker", "Docker Engine", True)]

        with patch("deploykit.gui_server.run_deployers", side_effect=fake_run):
            code, data = self.post("/api/batch", params)
            self.assertTrue(data["ok"], data)
            job, _ = self.wait_job()
        self.assertEqual(len(calls), 1)
        ids, opts = calls[0]
        self.assertEqual(ids, ["docker"])
        self.assertEqual(opts["mirror"], "cn")
        self.assertEqual(opts["docker_version"], "27")
        self.assertEqual(opts["node_major"], "22")
        item = job["result"]["items"][0]
        self.assertTrue(item["ok"])
        self.assertEqual(item["detail"], "部署成功 1/1")
        self.assertEqual(item["outcomes"][0]["rolled_back"], False)
        self.assertEqual(job["result"]["ok_count"], 1)

        # 失败并回滚
        def fake_fail(ctx, ids, notify=None):
            return [DeployOutcome("docker", "Docker Engine", False, "安装失败", rolled_back=True, rollback_message="已卸载新增软件包")]

        with patch("deploykit.gui_server.run_deployers", side_effect=fake_fail):
            code, data = self.post("/api/batch", params)
            self.assertTrue(data["ok"], data)
            job, _ = self.wait_job()
        item = job["result"]["items"][0]
        self.assertFalse(item["ok"])
        self.assertIn("已自动回滚", item["detail"])
        self.assertIn("Docker Engine: 安装失败", item["error"])
        self.assertTrue(item["outcomes"][0]["rolled_back"])
        self.assertEqual(job["result"]["ok_count"], 0)

    def test_09_batch_cancel_stops_before_next_host(self):
        created = []

        class FakeSession:
            def __init__(self, **kw):
                created.append(kw)

            def connect(self):
                raise SSHCancelled("任务已取消")

            def close(self):
                pass

        params = self.conn_params()
        params.update({"action": "detect", "targets": "10.0.0.1\n10.0.0.2\n10.0.0.3"})
        with patch("deploykit.gui_server.SSHSession", FakeSession):
            code, data = self.post("/api/batch", params)
            self.assertTrue(data["ok"], data)
            job, st = self.wait_job()
        self.assertEqual(len(created), 1, "取消后不应继续连接后续主机")
        res = job["result"]
        self.assertTrue(res["cancelled"])
        self.assertEqual(res["total"], 1)
        self.assertEqual(res["items"][0]["error"], "已取消")
        self.assertFalse(res["items"][0]["ok"])
        self.assertTrue(st["batch"]["cancelled"])

    def test_10_batch_synctime(self):
        from deploykit.timesync import TimeSyncResult

        fake = TimeSyncResult(
            target_epoch=1800000000,
            before_epoch=1800000060,
            after_epoch=1800000000,
            drift_before=60,
            drift_after=0,
            timezone="UTC",
            changed=True,
            hwclock="未写入硬件时钟（按选项跳过）",
            ntp="未检测到运行中的 NTP 服务（本次为手动校时）",
        )
        params = self.conn_params()
        params.update({"action": "synctime", "targets": f"127.0.0.1:{self.ssh.port}", "hwclock": False})
        with patch("deploykit.gui_server.sync_server_time", return_value=fake) as m:
            code, data = self.post("/api/batch", params)
            self.assertTrue(data["ok"], data)
            job, _ = self.wait_job()
        self.assertEqual(m.call_count, 1)
        self.assertIs(m.call_args.kwargs.get("write_hwclock"), False)
        item = job["result"]["items"][0]
        self.assertTrue(item["ok"])
        self.assertTrue(item["result"]["changed"])
        self.assertIn("服务器时间已同步", item["detail"])

    # ------------------------------------------------------------------ 多容器接口
    def test_11_container_deploy_bulk(self):
        code, data = self.post("/api/containers/deploy-bulk", {"text": ""})
        self.assertFalse(data["ok"])
        self.assertIn("没有可部署的容器", data["error"])
        code, data = self.post("/api/containers/deploy-bulk", {"text": "onlyname\n"})
        self.assertFalse(data["ok"])
        self.assertIn("第 1 行", data["error"])

        self.fake_ctx()
        fake_res = {"items": [{"name": "web", "ok": True}, {"name": "redis", "ok": False, "error": "拉取失败"}], "ok_count": 1, "fail_count": 1}
        with patch("deploykit.gui_server.deploy_containers", return_value=fake_res) as m, patch.object(
            self.state, "refresh_containers", lambda: []
        ):
            code, data = self.post(
                "/api/containers/deploy-bulk",
                {"text": "web | nginx:1.27\nredis | redis:7 | 6379:6379"},
            )
            self.assertTrue(data["ok"], data)
            job, _ = self.wait_job()
        self.assertEqual(job["kind"], "container")
        self.assertEqual(job["result"], fake_res)
        specs = m.call_args.args[1]
        self.assertEqual([s["name"] for s in specs], ["web", "redis"])
        self.assertEqual(specs[1]["ports"], ["6379:6379"])

        # 直接传 specs 数组
        with patch("deploykit.gui_server.deploy_containers", return_value={"items": [], "ok_count": 0, "fail_count": 0}) as m, patch.object(
            self.state, "refresh_containers", lambda: []
        ):
            code, data = self.post("/api/containers/deploy-bulk", {"specs": [{"name": "web", "image": "nginx:1.27"}]})
            self.assertTrue(data["ok"], data)
            self.wait_job()
        self.assertEqual(m.call_args.args[1][0]["name"], "web")
        code, data = self.post("/api/containers/deploy-bulk", {"specs": [{"name": "web", "image": "nginx"}, {"name": "web", "image": "redis"}]})
        self.assertFalse(data["ok"])
        self.assertIn("重复的容器名", data["error"])

    def test_12_container_upgrade_batch_and_single(self):
        self.fake_ctx()
        with patch("deploykit.gui_server.upgrade_containers", return_value={"items": [], "ok_count": 0, "fail_count": 0}) as m, patch.object(
            self.state, "refresh_containers", lambda: []
        ):
            code, data = self.post("/api/containers/upgrade", {"names": ["web", "db"], "image": "", "force": False})
            self.assertTrue(data["ok"], data)
            job, _ = self.wait_job()
        self.assertEqual(job["kind"], "container")
        self.assertIn("批量升级容器（2 个）", job["title"])
        self.assertEqual(m.call_args.args[1], ["web", "db"])
        self.assertIsNone(m.call_args.kwargs.get("image"))
        self.assertIs(m.call_args.kwargs.get("force"), False)

        with patch("deploykit.gui_server.upgrade_containers", return_value={"items": [], "ok_count": 0, "fail_count": 0}) as m, patch.object(
            self.state, "refresh_containers", lambda: []
        ):
            code, data = self.post("/api/containers/upgrade", {"names": ["web", "web", "db"], "image": "nginx:1.28"})
            self.assertTrue(data["ok"], data)
            self.wait_job()
        self.assertEqual(m.call_args.args[1], ["web", "db"])
        self.assertEqual(m.call_args.kwargs.get("image"), "nginx:1.28")

        # 空 names 回退到单容器
        with patch("deploykit.gui_server.upgrade_container", return_value={"changed": False}) as m, patch.object(
            self.state, "refresh_containers", lambda: []
        ):
            code, data = self.post("/api/containers/upgrade", {"names": [], "name": "web", "image": "", "force": False})
            self.assertTrue(data["ok"], data)
            self.wait_job()
        self.assertEqual(m.call_args.args[1], "web")

        # 非法容器名
        code, data = self.post("/api/containers/upgrade", {"names": ["bad name"]})
        self.assertFalse(data["ok"])
        code, data = self.post("/api/containers/upgrade", {"names": []})
        self.assertFalse(data["ok"])

    def test_13_container_action_batch(self):
        self.fake_ctx()
        with patch("deploykit.gui_server.container_actions", return_value={"items": [], "ok_count": 0, "fail_count": 0}) as m, patch.object(
            self.state, "refresh_containers", lambda: []
        ):
            code, data = self.post("/api/containers/action", {"names": ["web", "db", "web"], "action": "restart"})
            self.assertTrue(data["ok"], data)
            job, _ = self.wait_job()
        self.assertEqual(m.call_args.args[1:], (["web", "db"], "restart"))
        self.assertIn("批量重启容器（2 个）", job["title"])

        code, data = self.post("/api/containers/action", {"names": ["web"], "action": "killall"})
        self.assertFalse(data["ok"])
        self.assertIn("不支持的容器操作", data["error"])
        code, data = self.post("/api/containers/action", {"names": [], "action": "stop"})
        self.assertFalse(data["ok"])

        with patch("deploykit.gui_server.container_action", return_value={"name": "web", "action": "stop"}) as m, patch.object(
            self.state, "refresh_containers", lambda: []
        ):
            code, data = self.post("/api/containers/action", {"name": "web", "action": "stop"})
            self.assertTrue(data["ok"], data)
            self.wait_job()
        self.assertEqual(m.call_args.args[1:], ("web", "stop"))

    def test_14_batch_requires_no_existing_connection(self):
        # 批量操作不依赖左侧单机连接状态
        self.assertFalse(self.get_state()["connected"])
        params = self.conn_params()
        params.update({"action": "detect", "targets": f"127.0.0.1:{self.ssh.port}"})
        code, data = self.post("/api/batch", params)
        self.assertTrue(data["ok"], data)
        job, st = self.wait_job()
        self.assertEqual(job["result"]["ok_count"], 1)
        self.assertFalse(st["connected"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

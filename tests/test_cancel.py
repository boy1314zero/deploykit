"""任务取消测试：真实 mock SSH 会话中取消长命令，以及 GUI AppState 的取消流程。"""

import os
import sys
import threading
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.gui_server import AppState
from deploykit.ssh import SSHCancelled, SSHError, SSHSession
from tests.test_mock_ssh import MockSSHServer


class TestSessionCancel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = MockSSHServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def _session(self, **kw):
        params = dict(host="127.0.0.1", port=self.server.port, user="root", auth="password", password="secret", timeout=5)
        params.update(kw)
        s = SSHSession(**params)
        s.connect()
        return s

    def test_cancelled_is_not_ssh_error(self):
        # 刻意不继承 SSHError：部署器里的 except SSHError 回退逻辑不应吞掉取消
        self.assertFalse(issubclass(SSHCancelled, SSHError))
        self.assertTrue(issubclass(SSHError, RuntimeError))

    def test_cancel_interrupts_running_command(self):
        s = self._session()
        try:
            err = {}
            started = threading.Event()

            def run():
                started.set()
                try:
                    s.run("sleep 30")
                except Exception as e:  # noqa: BLE001
                    err["e"] = e

            t = threading.Thread(target=run, daemon=True)
            t.start()
            self.assertTrue(started.wait(2))
            time.sleep(0.4)
            t0 = time.time()
            s.cancel()
            t.join(timeout=5)
            self.assertFalse(t.is_alive(), "取消后命令应在短时间内中断")
            self.assertLess(time.time() - t0, 3)
            self.assertIsInstance(err.get("e"), SSHCancelled)
            self.assertTrue(s.cancelled)
            # 取消标记一次性消费：随后执行的回滚/收尾命令仍可正常执行
            res = s.run("echo after-cancel")
            self.assertEqual(res.out.strip(), "after-cancel")
            # clear_cancel 重置状态
            s.clear_cancel()
            self.assertFalse(s.cancelled)
        finally:
            s.close()

    def test_cancel_interrupts_run_script(self):
        s = self._session()
        try:
            err = {}
            started = threading.Event()

            def run():
                started.set()
                try:
                    s.run_script("set -e\necho start\nsleep 30\necho never\n")
                except Exception as e:  # noqa: BLE001
                    err["e"] = e

            t = threading.Thread(target=run, daemon=True)
            t.start()
            self.assertTrue(started.wait(2))
            time.sleep(0.5)
            s.cancel()
            t.join(timeout=5)
            self.assertFalse(t.is_alive())
            self.assertIsInstance(err.get("e"), SSHCancelled)
        finally:
            s.close()

    def test_cancel_before_command_is_consumed_once(self):
        s = self._session()
        try:
            s.cancel()
            with self.assertRaises(SSHCancelled):
                s.run("echo x")
            self.assertTrue(s.cancelled)
            # 第二次不再抛取消，正常返回
            self.assertEqual(s.run("echo y").out.strip(), "y")
        finally:
            s.close()


class TestAppStateCancel(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.server = MockSSHServer()

    @classmethod
    def tearDownClass(cls):
        cls.server.close()

    def _connect(self, state):
        res = state.connect(
            {
                "host": "127.0.0.1",
                "port": self.server.port,
                "user": "root",
                "auth": "password",
                "password": "secret",
            }
        )
        self.assertTrue(res.get("ok"), res)
        return res

    def test_cancel_without_job(self):
        state = AppState()
        ok, msg = state.cancel_job()
        self.assertFalse(ok)
        self.assertIn("没有正在执行的任务", msg)

    def test_cancel_running_job(self):
        state = AppState()
        try:
            self._connect(state)
            started = threading.Event()

            def slow():
                started.set()
                state.session.run("sleep 30")

            ok, job_id = state._start_job("audit", "慢任务", slow)
            self.assertTrue(ok)
            self.assertTrue(started.wait(3))
            time.sleep(0.4)
            ok, info = state.cancel_job()
            self.assertTrue(ok)
            self.assertEqual(info, job_id)
            deadline = time.time() + 5
            while state._job_running() and time.time() < deadline:
                time.sleep(0.02)
            self.assertFalse(state._job_running(), "任务应在取消后结束")
            self.assertTrue(state.job["cancelled"])
            self.assertTrue(state.job["cancel_requested"])
            self.assertIsNone(state.job["error"])
            self.assertTrue(any("慢任务已取消" in l["text"] for l in state.logs))
            # 取消后可继续启动新任务（取消标记已清除）
            ok, _ = state._start_job("audit", "新任务", lambda: {"fine": True})
            self.assertTrue(ok)
            deadline = time.time() + 5
            while state._job_running() and time.time() < deadline:
                time.sleep(0.02)
            self.assertFalse(state.job["cancelled"])
            self.assertEqual(state.job["result"], {"fine": True})
        finally:
            state.disconnect()

    def test_snapshot_job_fields(self):
        state = AppState()
        snap = state.snapshot(0)
        self.assertIn("batch", snap)
        self.assertIsNone(snap["batch"])
        state.job = {
            "id": "abc",
            "kind": "audit",
            "title": "t",
            "running": False,
            "error": None,
            "result": None,
            "cancelled": True,
            "cancel_requested": False,
        }
        snap = state.snapshot(0)
        self.assertTrue(snap["job"]["cancelled"])

    def test_snapshot_copies_mutable_job_and_batch(self):
        state = AppState()
        state.job = {
            "id": "j1",
            "kind": "audit",
            "title": "t",
            "running": True,
            "error": None,
            "result": None,
            "cancelled": False,
            "cancel_requested": False,
        }
        state.batch = {
            "action": "detect",
            "title": "批量检测",
            "at": "2026-01-01 00:00:00",
            "running": True,
            "cancelled": False,
            "items": [{"target": "a", "ok": False, "error": None, "detail": ""}],
        }
        snap = state.snapshot(0)
        # 快照返回后后台线程继续改写原对象，不应影响已取到的快照
        state.job["running"] = False
        state.batch["running"] = False
        state.batch["items"][0]["ok"] = True
        state.batch["items"].append({"target": "b", "ok": True, "error": None, "detail": ""})
        self.assertTrue(snap["job"]["running"])
        self.assertTrue(snap["batch"]["running"])
        self.assertFalse(snap["batch"]["items"][0]["ok"])
        self.assertEqual(len(snap["batch"]["items"]), 1)
        # 反之修改快照也不影响内部状态
        state.job["running"] = True
        snap2 = state.snapshot(0)
        snap2["job"]["running"] = False
        self.assertTrue(state.job["running"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

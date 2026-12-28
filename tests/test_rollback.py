"""部署失败回滚测试：快照、软件包卸载、受管文件恢复、服务状态恢复、取消与开关。"""

import os
import re
import sys
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.core import DeployOutcome, run_deployers
from deploykit.deployers import DeployContext, DeployError
from deploykit.rollback import RollbackSnapshot, list_packages, rollback_deploy, take_snapshot
from deploykit.ssh import CommandResult, SSHCancelled
from deploykit.system import SystemInfo

SYSTEM = SystemInfo("h", "Ubuntu 22.04", "ubuntu", "22.04", "debian", "apt", "systemd", "x86_64", "5.15")


class RBSSH:
    """回滚测试用 SSH 替身：维护已安装软件包、受管文件内容与 systemd 服务状态。"""

    user = "root"
    is_root = True

    def __init__(self, packages=None, files=None, units=None, pkg="apt"):
        self.packages = set(packages or [])
        self.files = dict(files or {})  # path -> content
        self.units = dict(units or {})  # unit -> active(bool)
        self.pkg = pkg
        self.commands = []
        self.scripts = []
        self.fail_purge = False
        self.fail_exists = set()

    # ---- 模拟文件接口 ----
    def exists(self, path, sudo=False):
        if path in self.fail_exists:
            raise RuntimeError("exists boom")
        return path in self.files

    def read_file(self, path, sudo=False):
        if path in self.fail_exists:
            raise RuntimeError("read boom")
        return self.files.get(path)

    def write_file(self, path, content, mode="0644", sudo=False):
        self.files[path] = content

    # ---- 模拟命令接口 ----
    def run(self, cmd, sudo=False, check=True, quiet=False, timeout=1800):
        self.commands.append(cmd)
        if "list-unit-files" in cmd:
            for unit, active in self.units.items():
                return CommandResult(0, f"{'ACTIVE' if active else 'INACTIVE'} {unit}\n")
            return CommandResult(0, "NONE\n")
        if "dpkg-query" in cmd or "rpm -qa" in cmd:
            if self.pkg not in ("apt", "dnf", "yum", "zypper"):
                return CommandResult(127, "")
            return CommandResult(0, "\n".join(sorted(self.packages)) + "\n")
        if "systemctl is-active" in cmd:
            m = re.search(r"is-active\s+(?:--quiet\s+)?['\"]?([\w.@-]+)", cmd)
            unit = m.group(1) if m else ""
            active = bool(self.units.get(unit))
            return CommandResult(0, "active\n" if active else "inactive\n")
        if cmd.startswith("systemctl start "):
            unit = cmd.split(" ", 2)[2].strip().strip("'\"")
            self.units[unit] = True
            return CommandResult(0, "")
        if cmd.startswith("systemctl stop "):
            unit = cmd.split(" ", 2)[2].strip().strip("'\"")
            self.units[unit] = False
            return CommandResult(0, "")
        if cmd.startswith("rm -f "):
            path = cmd[len("rm -f "):].strip().strip("'\"")
            self.files.pop(path, None)
            return CommandResult(0, "")
        return CommandResult(0, "")

    def run_script(self, script, sudo=False, check=True, quiet=False, timeout=1800):
        self.scripts.append(script)
        if "purge" in script or "remove" in script:
            if self.fail_purge:
                return CommandResult(1, "E: Unable to purge\n")
            for p in list(self.packages):
                if re.search(r"(?<![\w-])" + re.escape(p) + r"(?![\w-])", script):
                    self.packages.discard(p)
        return CommandResult(0, "")


def make_ctx(ssh, options=None, logs=None):
    return DeployContext(ssh=ssh, system=SYSTEM, options=options or {}, log=(logs.append if logs is not None else (lambda *_: None)))


class FakeDeployer:
    def __init__(self, did, name, deploy_fn=None, detect_fn=None, managed_files=("/etc/fake.conf",), service_units=("fake.service",)):
        self.id = did
        self.name = name
        self.managed_files = managed_files
        self.service_units = service_units
        self._deploy_fn = deploy_fn
        self._detect_fn = detect_fn
        self.deploy_calls = 0

    def detect(self, ctx):
        if self._detect_fn:
            return self._detect_fn(ctx)
        return None

    def deploy(self, ctx):
        self.deploy_calls += 1
        if self._deploy_fn:
            return self._deploy_fn(ctx)


class TestRollbackUnit(unittest.TestCase):
    def test_list_packages(self):
        ssh = RBSSH(packages={"base", "curl"})
        ctx = make_ctx(ssh)
        self.assertEqual(list_packages(ctx), {"base", "curl"})
        # 不支持的包管理器
        bad = make_ctx(RBSSH(packages={"base"}, pkg="apk"))
        self.assertIsNone(list_packages(bad))

    def test_snapshot_records_state(self):
        ssh = RBSSH(packages={"base"}, files={"/etc/fake.conf": "old"}, units={"fake.service": False})
        d = FakeDeployer("a", "A")
        snap = take_snapshot(make_ctx(ssh), d)
        self.assertEqual(snap.packages_before, {"base"})
        self.assertEqual(snap.files_before, {"/etc/fake.conf": (True, "old")})
        self.assertEqual(snap.service, ("fake.service", False))
        # 文件不存在时记录 (False, None)
        ssh2 = RBSSH(packages={"base"}, files={}, units={})
        snap2 = take_snapshot(make_ctx(ssh2), FakeDeployer("a", "A"))
        self.assertEqual(snap2.files_before, {"/etc/fake.conf": (False, None)})
        self.assertIsNone(snap2.service)

    def test_snapshot_unknown_file_marked_none(self):
        ssh = RBSSH(packages={"base"}, files={"/etc/fake.conf": "old"})
        ssh.fail_exists.add("/etc/fake.conf")
        snap = take_snapshot(make_ctx(ssh), FakeDeployer("a", "A"))
        self.assertEqual(snap.files_before["/etc/fake.conf"], (None, None))
        # 未知项回滚时跳过，不会误删
        ssh.files["/etc/fake.conf"] = "changed"
        res = rollback_deploy(make_ctx(ssh), FakeDeployer("a", "A"), snap)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(ssh.files["/etc/fake.conf"], "changed")

    def test_rollback_no_changes(self):
        ssh = RBSSH(packages={"base"}, files={"/etc/fake.conf": "old"}, units={"fake.service": True})
        ctx = make_ctx(ssh)
        d = FakeDeployer("a", "A")
        snap = take_snapshot(ctx, d)
        res = rollback_deploy(ctx, d, snap)
        self.assertTrue(res.ok)
        self.assertEqual(res.removed_packages, [])
        self.assertEqual(res.restored_files, [])
        self.assertEqual(res.message, "未检测到需要回滚的改动")
        self.assertEqual(ssh.scripts, [])

    def test_rollback_removes_added_packages_and_stops_started_service(self):
        ssh = RBSSH(packages={"base", "curl"}, files={}, units={"fake.service": False})
        ctx = make_ctx(ssh)
        d = FakeDeployer("a", "A")
        snap = take_snapshot(ctx, d)
        # 模拟部署：新增软件包、新建配置、启动服务
        ssh.packages.add("fake-pkg")
        ssh.files["/etc/fake.conf"] = "new"
        ssh.units["fake.service"] = True
        res = rollback_deploy(ctx, d, snap)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(res.removed_packages, ["fake-pkg"])
        self.assertEqual(ssh.packages, {"base", "curl"})
        self.assertNotIn("/etc/fake.conf", ssh.files)
        self.assertIn("/etc/fake.conf", res.restored_files)
        self.assertFalse(ssh.units["fake.service"])
        self.assertIn("已卸载新增软件包 1 个", res.message)
        self.assertIn("已删除新建文件 /etc/fake.conf", res.message)
        self.assertIn("已停止服务 fake.service", res.message)
        self.assertTrue(any("apt-get purge" in s and "fake-pkg" in s for s in ssh.scripts))

    def test_rollback_restores_changed_file_and_restarts_stopped_service(self):
        ssh = RBSSH(packages={"base"}, files={"/etc/fake.conf": "old"}, units={"fake.service": True})
        ctx = make_ctx(ssh)
        d = FakeDeployer("a", "A")
        snap = take_snapshot(ctx, d)
        ssh.files["/etc/fake.conf"] = "new"
        ssh.units["fake.service"] = False
        res = rollback_deploy(ctx, d, snap)
        self.assertTrue(res.ok, res.message)
        self.assertEqual(ssh.files["/etc/fake.conf"], "old")
        self.assertEqual(res.restored_files, ["/etc/fake.conf"])
        self.assertTrue(ssh.units["fake.service"])
        self.assertEqual(res.removed_packages, [])
        self.assertIn("已恢复文件 /etc/fake.conf", res.message)
        self.assertIn("已重新启动服务 fake.service", res.message)

    def test_rollback_purge_failure_reported_but_other_items_still_handled(self):
        ssh = RBSSH(packages={"base"}, files={}, units={"fake.service": False})
        ctx = make_ctx(ssh)
        d = FakeDeployer("a", "A")
        snap = take_snapshot(ctx, d)
        ssh.packages.add("fake-pkg")
        ssh.files["/etc/fake.conf"] = "new"
        ssh.units["fake.service"] = True
        ssh.fail_purge = True
        res = rollback_deploy(ctx, d, snap)
        self.assertFalse(res.ok)
        self.assertIn("回滚未完全成功", res.message)
        self.assertIn("卸载软件包失败", res.message)
        self.assertIn("fake-pkg", ssh.packages)
        # 其余项仍被处理
        self.assertNotIn("/etc/fake.conf", ssh.files)
        self.assertFalse(ssh.units["fake.service"])

    def test_rollback_result_as_dict(self):
        res = rollback_deploy(make_ctx(RBSSH()), FakeDeployer("a", "A"), RollbackSnapshot())
        d = res.as_dict()
        self.assertEqual(set(d), {"ok", "removed_packages", "restored_files", "message"})


class TestRunDeployersRollback(unittest.TestCase):
    def _patch(self, mapping):
        return patch("deploykit.core.get_deployer", side_effect=lambda did: mapping.get(did))

    def test_success_keeps_changes(self):
        ssh = RBSSH(packages={"base"}, files={}, units={})

        def deploy(ctx):
            ssh.packages.add("fake-pkg")
            ssh.files["/etc/fake.conf"] = "new"

        d = FakeDeployer("fake", "Fake", deploy)
        logs = []
        with self._patch({"fake": d}):
            outs = run_deployers(make_ctx(ssh, logs=logs), ["fake"], notify=lambda lvl, txt: logs.append((lvl, txt)))
        self.assertEqual(len(outs), 1)
        self.assertTrue(outs[0].ok)
        self.assertFalse(outs[0].rolled_back)
        self.assertEqual(outs[0].rollback_message, "")
        self.assertIn("fake-pkg", ssh.packages)
        self.assertEqual(ssh.files["/etc/fake.conf"], "new")
        self.assertFalse(any("回滚" in txt for _, txt in logs))

    def test_failure_rolls_back_and_continues_with_next(self):
        ssh = RBSSH(packages={"base"}, files={}, units={"fake.service": False})

        def deploy_fail(ctx):
            ssh.packages.add("bad-pkg")
            ssh.files["/etc/fake.conf"] = "new"
            ssh.units["fake.service"] = True
            raise DeployError("安装失败")

        def deploy_ok(ctx):
            ssh.packages.add("good-pkg")

        a = FakeDeployer("a", "A", deploy_fail)
        b = FakeDeployer("b", "B", deploy_ok, managed_files=())
        logs = []
        with self._patch({"a": a, "b": b}):
            outs = run_deployers(make_ctx(ssh, logs=logs), ["a", "b"], notify=lambda lvl, txt: logs.append((lvl, txt)))
        self.assertEqual([o.deployer_id for o in outs], ["a", "b"])
        self.assertFalse(outs[0].ok)
        self.assertEqual(outs[0].message, "安装失败")
        self.assertTrue(outs[0].rolled_back)
        self.assertIn("bad-pkg", outs[0].rollback_message)
        self.assertNotIn("bad-pkg", ssh.packages)
        self.assertNotIn("/etc/fake.conf", ssh.files)
        self.assertFalse(ssh.units["fake.service"])
        # 后一个部署项照常执行
        self.assertTrue(outs[1].ok)
        self.assertTrue(outs[1].rolled_back is False)
        self.assertIn("good-pkg", ssh.packages)
        # 日志里有开始回滚 / 回滚结果
        self.assertTrue(any(lvl == "info" and "开始回滚 A" in txt for lvl, txt in logs))
        self.assertTrue(any("回滚结果:" in txt for _, txt in logs))

    def test_cancel_stops_remaining_and_rolls_back(self):
        ssh = RBSSH(packages={"base"}, files={}, units={})

        def deploy_cancel(ctx):
            ssh.packages.add("half-pkg")
            raise SSHCancelled("任务已取消")

        a = FakeDeployer("a", "A", deploy_cancel)
        b = FakeDeployer("b", "B", lambda ctx: None)
        with self._patch({"a": a, "b": b}):
            outs = run_deployers(make_ctx(ssh), ["a", "b"], notify=lambda *_: None)
        self.assertEqual([o.deployer_id for o in outs], ["a", "b"])
        self.assertTrue(outs[0].cancelled)
        self.assertFalse(outs[0].ok)
        self.assertEqual(outs[0].message, "任务已取消")
        self.assertTrue(outs[0].rolled_back)
        self.assertNotIn("half-pkg", ssh.packages)
        self.assertTrue(outs[1].cancelled)
        self.assertEqual(outs[1].message, "未执行（前序任务已取消）")
        self.assertEqual(b.deploy_calls, 0)

    def test_cancel_during_snapshot_skips_deploy(self):
        ssh = RBSSH(packages={"base"})

        def detect_cancel(ctx):
            raise SSHCancelled("任务已取消")

        a = FakeDeployer("a", "A", lambda ctx: None, detect_fn=detect_cancel)
        b = FakeDeployer("b", "B", lambda ctx: None)
        with self._patch({"a": a, "b": b}):
            outs = run_deployers(make_ctx(ssh), ["a", "b"], notify=lambda *_: None)
        self.assertEqual(len(outs), 2)
        self.assertTrue(outs[0].cancelled)
        self.assertTrue(outs[1].cancelled)
        self.assertEqual(a.deploy_calls, 0)
        self.assertEqual(b.deploy_calls, 0)
        self.assertEqual(outs[1].message, "未执行（前序任务已取消）")

    def test_no_rollback_option_disables_snapshot_and_rollback(self):
        ssh = RBSSH(packages={"base"}, files={}, units={})

        def deploy_fail(ctx):
            ssh.packages.add("bad-pkg")
            raise DeployError("boom")

        a = FakeDeployer("a", "A", deploy_fail)
        with self._patch({"a": a}):
            outs = run_deployers(make_ctx(ssh, options={"rollback": False}), ["a"], notify=lambda *_: None)
        self.assertFalse(outs[0].ok)
        self.assertFalse(outs[0].rolled_back)
        self.assertEqual(outs[0].rollback_message, "")
        self.assertIn("bad-pkg", ssh.packages)
        # 未记录快照：不应执行 dpkg-query
        self.assertFalse(any("dpkg-query" in c for c in ssh.commands))
        self.assertEqual(ssh.scripts, [])

    def test_outcome_as_dict(self):
        o = DeployOutcome("a", "A", False, "x", rolled_back=True, rollback_message="y", cancelled=True)
        d = o.as_dict()
        self.assertEqual(
            d,
            {"id": "a", "name": "A", "ok": False, "message": "x", "rolled_back": True, "rollback_message": "y", "cancelled": True},
        )


if __name__ == "__main__":
    unittest.main(verbosity=2)

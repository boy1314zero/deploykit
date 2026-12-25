"""服务器时间同步（以本机时间为准）逻辑与 CLI 测试。"""

import calendar
import contextlib
import io
import json
import os
import re
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.cli import _cmd_synctime, build_parser
from deploykit.deployers.base import DeployContext, DeployError
from deploykit.ssh import SSHError
from deploykit.system import SystemInfo
from deploykit.timesync import TimeSyncResult, read_remote_clock, sync_server_time

NOW = 1_800_000_000.0


class _Res:
    def __init__(self, rc, out):
        self.rc = rc
        self.out = out


class FakeSSH:
    """模拟远端 date / hwclock / systemctl 行为。"""

    def __init__(self, remote_epoch, hw="OK", ntp="DONE", fail_set=False):
        self.remote_epoch = remote_epoch
        self.hw = hw
        self.ntp = ntp
        self.fail_set = fail_set
        self.run_calls = []
        self.script_calls = []
        self.closed = False

    def run(self, cmd, **kw):
        self.run_calls.append((cmd, kw))
        if cmd.startswith("date '+%s"):
            txt = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(self.remote_epoch))
            return _Res(0, f"{self.remote_epoch}|UTC|{txt}\n")
        if "hwclock" in cmd:
            return _Res(0, self.hw + "\n")
        if "systemd-timesyncd" in cmd:
            return _Res(0, self.ntp + "\n")
        return _Res(0, "")

    def run_script(self, script, **kw):
        self.script_calls.append((script, kw))
        if self.fail_set:
            raise SSHError("命令执行失败 (rc=1): date")
        m = re.search(r'date -u -s "([^"]+)"', script)
        if m:
            self.remote_epoch = calendar.timegm(time.strptime(m.group(1), "%Y-%m-%d %H:%M:%S"))
        return _Res(0, f"{self.remote_epoch}\n")

    def close(self):
        self.closed = True


def make_ctx(ssh):
    sysinfo = SystemInfo("h", "Linux", "ubuntu", "24.04", "debian", "apt", "systemd", "x86_64", "6.8")
    return DeployContext(ssh=ssh, system=sysinfo, options={}, log=lambda m: None)


class TestTimeSync(unittest.TestCase):
    def test_read_remote_clock(self):
        ssh = FakeSSH(int(NOW) + 5)
        epoch, tz = read_remote_clock(ssh)
        self.assertEqual(epoch, int(NOW) + 5)
        self.assertEqual(tz, "UTC")

    def test_sync_fast_server(self):
        ssh = FakeSSH(int(NOW) + 120)
        logs = []
        ctx = make_ctx(ssh)
        ctx.log = logs.append
        res = sync_server_time(ctx, now=NOW)
        self.assertTrue(res.changed)
        self.assertEqual(res.drift_before, 120)
        self.assertEqual(res.target_epoch, int(NOW))
        self.assertEqual(res.after_epoch, int(NOW))
        self.assertLessEqual(abs(res.drift_after), 1)
        self.assertEqual(ssh.remote_epoch, int(NOW))
        self.assertIn("已写入硬件时钟", res.hwclock)
        self.assertIn("未检测到运行中的 NTP 服务", res.ntp)
        self.assertIn("服务器时间已同步", res.summary())
        self.assertIn("+120", res.summary())
        # 设置时间走 sudo 且带 UTC 字符串
        script, kw = ssh.script_calls[0]
        self.assertTrue(kw.get("sudo"))
        self.assertIn(time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime(int(NOW))), script)
        self.assertIn("@1800000000", script)
        # hwclock 与 NTP 命令也走 sudo
        hw_calls = [kw for cmd, kw in ssh.run_calls if "hwclock" in cmd]
        self.assertEqual(len(hw_calls), 1)
        self.assertTrue(hw_calls[0].get("sudo"))
        ntp_calls = [kw for cmd, kw in ssh.run_calls if "systemd-timesyncd" in cmd]
        self.assertEqual(len(ntp_calls), 1)
        self.assertTrue(ntp_calls[0].get("sudo"))
        self.assertTrue(any("本机当前时间" in x for x in logs))
        self.assertTrue(any("偏差 +120 秒" in x for x in logs))

    def test_sync_slow_server(self):
        ssh = FakeSSH(int(NOW) - 300)
        res = sync_server_time(make_ctx(ssh), now=NOW)
        self.assertTrue(res.changed)
        self.assertEqual(res.drift_before, -300)
        self.assertEqual(ssh.remote_epoch, int(NOW))
        self.assertIn("-300", res.summary())

    def test_within_threshold_skips_changes(self):
        ssh = FakeSSH(int(NOW) + 1)
        res = sync_server_time(make_ctx(ssh), now=NOW)
        self.assertFalse(res.changed)
        self.assertEqual(res.drift_before, 1)
        self.assertEqual(ssh.script_calls, [])
        self.assertEqual(res.hwclock, "")
        self.assertEqual(res.ntp, "")
        self.assertIn("无需校准", res.summary())

    def test_skip_hwclock_option(self):
        ssh = FakeSSH(int(NOW) + 90)
        res = sync_server_time(make_ctx(ssh), now=NOW, write_hwclock=False)
        self.assertTrue(res.changed)
        self.assertEqual(ssh.remote_epoch, int(NOW))
        self.assertIn("未写入硬件时钟", res.hwclock)
        self.assertFalse(any("hwclock" in cmd for cmd, _ in ssh.run_calls))
        # NTP 仍会处理
        self.assertTrue(any("systemd-timesyncd" in cmd for cmd, _ in ssh.run_calls))
        self.assertIn("未检测到运行中的 NTP 服务", res.ntp)

    def test_hwclock_missing_and_fail(self):
        res = sync_server_time(make_ctx(FakeSSH(int(NOW) + 60, hw="MISSING")), now=NOW)
        self.assertIn("未找到 hwclock", res.hwclock)
        res = sync_server_time(make_ctx(FakeSSH(int(NOW) + 60, hw="FAIL")), now=NOW)
        self.assertIn("硬件时钟写入失败", res.hwclock)

    def test_ntp_restart_and_failure_notes(self):
        res = sync_server_time(make_ctx(FakeSSH(int(NOW) + 60, ntp="RESTARTED=chronyd\nDONE")), now=NOW)
        self.assertIn("已重启时间同步服务 chronyd", res.ntp)
        res = sync_server_time(make_ctx(FakeSSH(int(NOW) + 60, ntp="RESTART_FAILED=ntpd\nDONE")), now=NOW)
        self.assertIn("重启失败: ntpd", res.ntp)

    def test_set_time_failure_raises_deploy_error(self):
        ssh = FakeSSH(int(NOW) + 60, fail_set=True)
        with self.assertRaises(DeployError) as cm:
            sync_server_time(make_ctx(ssh), now=NOW)
        self.assertIn("设置服务器时间失败", str(cm.exception))
        self.assertIn("sudo", str(cm.exception))

    def test_as_dict(self):
        res = TimeSyncResult(
            target_epoch=1, before_epoch=2, after_epoch=1, drift_before=1, drift_after=0,
            timezone="CST", changed=True, hwclock="hw", ntp="ntp",
        )
        d = res.as_dict()
        self.assertEqual(
            set(d),
            {"target_epoch", "before_epoch", "after_epoch", "drift_before", "drift_after",
             "timezone", "changed", "hwclock", "ntp"},
        )

    def test_cli_parser(self):
        p = build_parser()
        args = p.parse_args(["synctime", "-H", "1.2.3.4", "--auth", "password"])
        self.assertEqual(args.command, "synctime")
        self.assertEqual(args.host, "1.2.3.4")
        args = p.parse_args(["time", "-H", "1.2.3.4"])
        self.assertEqual(args.command, "time")
        self.assertEqual(args.host, "1.2.3.4")
        args = p.parse_args(["synctime", "-H", "1.2.3.4"])
        self.assertFalse(args.no_hwclock)
        args = p.parse_args(["synctime", "-H", "1.2.3.4", "--no-hwclock"])
        self.assertTrue(args.no_hwclock)

    def test_cli_cmd_synctime_outputs(self):
        ssh = FakeSSH(int(NOW) + 60)
        res = TimeSyncResult(
            target_epoch=int(NOW), before_epoch=int(NOW) + 60, after_epoch=int(NOW), drift_before=60,
            drift_after=0, timezone="UTC", changed=True, hwclock="已写入硬件时钟（hwclock --systohc）",
            ntp="未检测到运行中的 NTP 服务（本次为手动校时）",
        )
        args = build_parser().parse_args(["synctime", "-H", "1.2.3.4"])
        with patch("deploykit.cli._session_from_args", return_value=ssh), \
                patch("deploykit.cli.detect_system", return_value=make_ctx(ssh).system), \
                patch("deploykit.cli.sync_server_time", return_value=res) as m_sync:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = _cmd_synctime(args)
        self.assertEqual(rc, 0)
        self.assertTrue(ssh.closed)
        self.assertTrue(m_sync.call_args.kwargs.get("write_hwclock"))
        out = buf.getvalue()
        self.assertIn("服务器时间已同步", out)
        self.assertIn("硬件时钟", out)

        # --no-hwclock：不写硬件时钟
        args = build_parser().parse_args(["synctime", "-H", "1.2.3.4", "--no-hwclock"])
        with patch("deploykit.cli._session_from_args", return_value=FakeSSH(0)), \
                patch("deploykit.cli.detect_system", return_value=make_ctx(ssh).system), \
                patch("deploykit.cli.sync_server_time", return_value=res) as m_sync:
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = _cmd_synctime(args)
        self.assertEqual(rc, 0)
        self.assertIs(m_sync.call_args.kwargs.get("write_hwclock"), False)

        # JSON 模式
        args = build_parser().parse_args(["synctime", "-H", "1.2.3.4", "--json"])
        with patch("deploykit.cli._session_from_args", return_value=FakeSSH(0)), \
                patch("deploykit.cli.detect_system", return_value=make_ctx(ssh).system), \
                patch("deploykit.cli.sync_server_time", return_value=res):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = _cmd_synctime(args)
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        self.assertEqual(data["drift_before"], 60)
        self.assertTrue(data["changed"])

        # 失败时返回 1 并输出错误
        args = build_parser().parse_args(["synctime", "-H", "1.2.3.4", "--json"])
        with patch("deploykit.cli._session_from_args", return_value=FakeSSH(0)), \
                patch("deploykit.cli.detect_system", return_value=make_ctx(ssh).system), \
                patch("deploykit.cli.sync_server_time", side_effect=DeployError("设置服务器时间失败: 需要 sudo")):
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                rc = _cmd_synctime(args)
        self.assertEqual(rc, 1)
        self.assertIn("设置服务器时间失败", json.loads(buf.getvalue())["error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""主机资源占用（内存 / 磁盘）采集与解析测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.system import ResourceStats, collect_resources, parse_resource_stats

SAMPLE = """MEM_TOTAL=8192000
MEM_AVAIL=4096000
SWAP_TOTAL=2097152
SWAP_FREE=1048576
DISK_TOTAL=41152736
DISK_USED=12582912
DISK_AVAIL=28569824
DISK_MOUNT=/
LOAD1=0.52
LOAD5=0.48
LOAD15=0.45
CPU_CORES=4
UPTIME=93784
"""


class _Result:
    def __init__(self, out: str):
        self.rc = 0
        self.out = out


class FakeSSH:
    def __init__(self, out: str):
        self.out = out
        self.calls: list[tuple[str, dict]] = []

    def run_script(self, script: str, **kw):
        self.calls.append((script, kw))
        return _Result(self.out)


class TestResourceStats(unittest.TestCase):
    def test_parse_sample(self):
        s = parse_resource_stats(SAMPLE)
        self.assertEqual(s.mem_total_kb, 8192000)
        self.assertEqual(s.mem_available_kb, 4096000)
        self.assertEqual(s.mem_used_kb, 4096000)
        self.assertEqual(s.mem_percent, 50.0)
        self.assertEqual(s.swap_total_kb, 2097152)
        self.assertEqual(s.swap_used_kb, 1048576)
        self.assertEqual(s.swap_percent, 50.0)
        self.assertEqual(s.disk_total_kb, 41152736)
        self.assertEqual(s.disk_used_kb, 12582912)
        self.assertEqual(s.disk_avail_kb, 28569824)
        self.assertEqual(s.disk_mount, "/")
        # df 口径：used / (used + avail)
        self.assertAlmostEqual(s.disk_percent, 30.6, places=1)
        self.assertAlmostEqual(s.load1, 0.52)
        self.assertAlmostEqual(s.load5, 0.48)
        self.assertAlmostEqual(s.load15, 0.45)
        self.assertEqual(s.cpu_cores, 4)
        self.assertAlmostEqual(s.load_percent, 13.0, places=1)
        self.assertEqual(s.uptime_sec, 93784)

    def test_parse_empty_and_garbage(self):
        for text in ("", "nothing here", "MEM_TOTAL=abc\nDISK_USED=-5\nDISK_MOUNT=\nLOAD1=oops\nUPTIME=-3\n"):
            s = parse_resource_stats(text)
            self.assertEqual(s.mem_total_kb, 0)
            self.assertEqual(s.mem_used_kb, 0)
            self.assertEqual(s.mem_percent, 0.0)
            self.assertEqual(s.disk_percent, 0.0)
            self.assertEqual(s.disk_mount, "/")
            self.assertEqual(s.load1, 0.0)
            self.assertEqual(s.cpu_cores, 0)
            self.assertEqual(s.load_percent, 0.0)
            self.assertEqual(s.uptime_sec, 0)

    def test_zero_totals_do_not_divide_by_zero(self):
        s = ResourceStats()
        self.assertEqual(s.mem_percent, 0.0)
        self.assertEqual(s.swap_percent, 0.0)
        self.assertEqual(s.disk_percent, 0.0)
        self.assertEqual(s.load_percent, 0.0)
        self.assertEqual(s.summary(), "资源占用未知")

    def test_disk_percent_fallback_to_total(self):
        s = ResourceStats(disk_total_kb=1000, disk_used_kb=250, disk_avail_kb=0)
        self.assertEqual(s.disk_percent, 25.0)

    def test_summary_format(self):
        s = parse_resource_stats(SAMPLE)
        text = s.summary()
        self.assertIn("内存 3.9 GB / 7.8 GB（50%）", text)
        self.assertIn("存储 / 12.0 GB / 39.2 GB（31%）", text)
        self.assertIn("CPU 负载 0.52 / 0.48 / 0.45（4 核）", text)
        self.assertIn("运行 1 天 2 小时", text)

    def test_uptime_format(self):
        from deploykit.system import _fmt_uptime

        self.assertEqual(_fmt_uptime(0), "未知")
        self.assertEqual(_fmt_uptime(59), "0 分")
        self.assertEqual(_fmt_uptime(3600 + 5 * 60), "1 小时 5 分")
        self.assertEqual(_fmt_uptime(86400 * 3 + 3600 * 4 + 60), "3 天 4 小时")

    def test_as_dict_contains_derived_fields(self):
        d = parse_resource_stats(SAMPLE).as_dict()
        for key in (
            "mem_total_kb", "mem_used_kb", "mem_available_kb", "mem_percent",
            "swap_total_kb", "swap_used_kb", "swap_percent",
            "disk_total_kb", "disk_used_kb", "disk_avail_kb", "disk_percent", "disk_mount",
            "load1", "load5", "load15", "cpu_cores", "load_percent", "uptime_sec",
        ):
            self.assertIn(key, d)
        self.assertEqual(d["mem_percent"], 50.0)
        self.assertEqual(d["cpu_cores"], 4)
        self.assertEqual(d["load_percent"], 13.0)
        self.assertEqual(d["uptime_sec"], 93784)

    def test_collect_resources_calls_readonly_script(self):
        ssh = FakeSSH(SAMPLE)
        s = collect_resources(ssh, timeout=12)
        self.assertEqual(s.mem_total_kb, 8192000)
        self.assertEqual(len(ssh.calls), 1)
        script, kw = ssh.calls[0]
        self.assertIn("/proc/meminfo", script)
        self.assertIn("df -Pk /", script)
        self.assertIn("/proc/loadavg", script)
        self.assertIn("/proc/cpuinfo", script)
        self.assertIn("/proc/uptime", script)
        self.assertFalse(kw.get("sudo"))
        self.assertFalse(kw.get("check"))
        self.assertTrue(kw.get("quiet"))
        self.assertEqual(kw.get("timeout"), 12)

    def test_collect_resources_script_runs_on_local_shell(self):
        """脚本本身语法正确且能输出可解析的键值（Git Bash / Linux 均可运行）。"""
        import shutil
        import subprocess

        bash = shutil.which("bash")
        if not bash:
            self.skipTest("本机没有 bash")
        from deploykit.system import _RESOURCE_SCRIPT

        out = subprocess.run([bash, "-c", _RESOURCE_SCRIPT], capture_output=True, text=True, timeout=30)
        s = parse_resource_stats(out.stdout)
        self.assertGreater(s.mem_total_kb, 0, out.stdout + out.stderr)
        self.assertGreater(s.disk_total_kb, 0, out.stdout + out.stderr)


if __name__ == "__main__":
    unittest.main(verbosity=2)

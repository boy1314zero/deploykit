"""批量主机目标解析测试：host / host:port / user@host:port、去重、注释与错误提示。"""

import os
import sys
import tempfile
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.batch import Target, parse_hosts_text, parse_target_line, parse_targets
from deploykit import cli
from deploykit.system import SystemInfo

SYSTEM = SystemInfo("h", "Ubuntu 22.04", "ubuntu", "22.04", "debian", "apt", "systemd", "x86_64", "5.15")


class TestTargetLine(unittest.TestCase):
    def test_basic_forms(self):
        self.assertEqual(parse_target_line("192.168.1.10"), Target("192.168.1.10", 0, ""))
        self.assertEqual(parse_target_line("192.168.1.10:2222"), Target("192.168.1.10", 2222, ""))
        self.assertEqual(parse_target_line("root@192.168.1.10"), Target("192.168.1.10", 0, "root"))
        self.assertEqual(parse_target_line("deploy@example.com:2200"), Target("example.com", 2200, "deploy"))
        self.assertEqual(parse_target_line("  host-1.local  "), Target("host-1.local", 0, ""))
        self.assertEqual(parse_target_line("10.0.0.1", lineno=3), Target("10.0.0.1", 0, ""))

    def test_label(self):
        self.assertEqual(Target("1.2.3.4").label(), "root@1.2.3.4:22")
        self.assertEqual(Target("1.2.3.4", 2222, "ops").label(), "ops@1.2.3.4:2222")
        self.assertEqual(Target("1.2.3.4").label(default_user="ubuntu", default_port=2200), "ubuntu@1.2.3.4:2200")

    def test_errors(self):
        bad_cases = [
            ("", "主机不能为空"),
            ("   ", "主机不能为空"),
            ("1.2.3.4 5.6.7.8", "空白"),
            ("1.2.3.4:0", "端口超出范围"),
            ("1.2.3.4:70000", "端口超出范围"),
            ("1.2.3.4:abc", "端口不合法"),
            ("1.2.3.4:", "端口不合法"),
            ("bad$user@1.2.3.4", "用户名不合法"),
            ("@1.2.3.4", "用户名不合法"),
            ("-bad.example.com", "主机名不合法"),
            ("bad_host!", "主机名不合法"),
            ("a..b", "主机名不合法"),
        ]
        for raw, msg in bad_cases:
            with self.assertRaises(ValueError, msg=raw) as cm:
                parse_target_line(raw)
            self.assertIn(msg, str(cm.exception), raw)

    def test_lineno_in_error(self):
        with self.assertRaises(ValueError) as cm:
            parse_target_line("bad host", lineno=4)
        self.assertIn("第 4 行", str(cm.exception))


class TestParseTargets(unittest.TestCase):
    def test_comments_blank_and_dedupe(self):
        text = "\n".join(
            [
                "# 生产环境",
                "",
                "192.168.1.10",
                "  root@192.168.1.10:22  ",
                "192.168.1.10",
                "192.168.1.11:2222",
                "  # 缩进注释",
                "ROOT@Example.COM:2222",
                "root@example.com:2222",
            ]
        )
        ts = parse_targets(text)
        # root@192.168.1.10:22 与 192.168.1.10 的 (user, host, port) 不同（默认 user 为空），保留
        self.assertEqual(
            ts,
            [
                Target("192.168.1.10", 0, ""),
                Target("192.168.1.10", 22, "root"),
                Target("192.168.1.11", 2222, ""),
                Target("Example.COM", 2222, "ROOT"),
            ],
        )

    def test_empty_raises(self):
        for text in ("", "\n\n", "# only comment\n   \n"):
            with self.assertRaises(ValueError) as cm:
                parse_targets(text)
            self.assertIn("主机清单为空", str(cm.exception))

    def test_error_has_line_number(self):
        with self.assertRaises(ValueError) as cm:
            parse_targets("1.2.3.4\n\nbad host!\n")
        self.assertIn("第 3 行", str(cm.exception))

    def test_too_many_targets(self):
        text = "\n".join(f"10.0.0.{i}" for i in range(101))
        with self.assertRaises(ValueError) as cm:
            parse_targets(text)
        self.assertIn("主机数量过多", str(cm.exception))
        # 100 台以内允许
        ok = parse_targets("\n".join(f"10.0.0.{i}" for i in range(100)))
        self.assertEqual(len(ok), 100)

    def test_parse_hosts_text_merges_file_and_comma_hosts(self):
        ts = parse_hosts_text("1.2.3.4, 5.6.7.8:2200", "9.9.9.9\n1.2.3.4\n# c\n")
        self.assertEqual(
            ts,
            [Target("9.9.9.9"), Target("1.2.3.4"), Target("5.6.7.8", 2200)],
        )
        self.assertEqual(parse_hosts_text("1.2.3.4"), [Target("1.2.3.4")])
        self.assertEqual(parse_hosts_text("", "a.example.com\n"), [Target("a.example.com")])
        with self.assertRaises(ValueError) as cm:
            parse_hosts_text("", "")
        self.assertIn("至少一台主机", str(cm.exception))


class TestCliBatchArgs(unittest.TestCase):
    def test_parser_hosts_and_rollback_options(self):
        parser = cli.build_parser()
        a = parser.parse_args(["run", "-H", "1.2.3.4,5.6.7.8", "-e", "docker", "--no-rollback"])
        self.assertEqual(a.host, "1.2.3.4,5.6.7.8")
        self.assertEqual(a.hosts_file, "")
        self.assertTrue(a.no_rollback)
        a = parser.parse_args(["run", "--hosts-file", "hosts.txt", "-e", "nginx"])
        self.assertEqual(a.hosts_file, "hosts.txt")
        self.assertEqual(a.host, "")
        self.assertFalse(a.no_rollback)
        a = parser.parse_args(["audit", "--hosts-file", "hosts.txt"])
        self.assertEqual(a.hosts_file, "hosts.txt")
        a = parser.parse_args(["containers", "--hosts-file", "hosts.txt", "list"])
        self.assertEqual((a.command, a.action, a.hosts_file), ("containers", "list", "hosts.txt"))
        a = parser.parse_args(["synctime", "-H", "1.2.3.4", "--no-hwclock"])
        self.assertEqual((a.host, a.no_hwclock), ("1.2.3.4", True))
        a = parser.parse_args(["containers", "-H", "1.2.3.4", "deploy", "--spec-file", "c.txt"])
        self.assertEqual(a.spec_file, "c.txt")

    def test_collect_targets_from_file(self):
        parser = cli.build_parser()
        with tempfile.TemporaryDirectory() as tmp:
            path = os.path.join(tmp, "hosts.txt")
            with open(path, "w", encoding="utf-8-sig") as f:
                f.write("# 注释\n192.168.1.10\nroot@192.168.1.11:2222\n")
            a = parser.parse_args(["audit", "--hosts-file", path])
            ts = cli._collect_targets(a)
            self.assertEqual(ts, [Target("192.168.1.10"), Target("192.168.1.11", 2222, "root")])
            # 文件不存在报错
            a = parser.parse_args(["audit", "--hosts-file", os.path.join(tmp, "nope.txt")])
            with self.assertRaises(ValueError) as cm:
                cli._collect_targets(a)
            self.assertIn("无法读取主机清单文件", str(cm.exception))
        # 仅 -H 多台
        a = parser.parse_args(["run", "-H", "1.2.3.4,5.6.7.8:2200", "-e", "docker"])
        self.assertEqual(cli._collect_targets(a), [Target("1.2.3.4"), Target("5.6.7.8", 2200)])
        # 都没给
        a = parser.parse_args(["run", "-e", "docker"])
        with self.assertRaises(ValueError) as cm:
            cli._collect_targets(a)
        self.assertIn("至少一台主机", str(cm.exception))

    def test_is_plain_target(self):
        parser = cli.build_parser()
        a = parser.parse_args(["audit", "-H", "1.2.3.4"])
        self.assertTrue(cli._is_plain_target(a, Target("1.2.3.4")))
        self.assertFalse(cli._is_plain_target(a, Target("1.2.3.4", 2222)))
        self.assertFalse(cli._is_plain_target(a, Target("1.2.3.4", 0, "root")))
        self.assertFalse(cli._is_plain_target(a, Target("5.6.7.8")))
        a = parser.parse_args(["audit", "--hosts-file", "h.txt"])
        self.assertFalse(cli._is_plain_target(a, Target("1.2.3.4")))


class TestCliBatchRun(unittest.TestCase):
    def _parse(self, argv):
        return cli.build_parser().parse_args(argv)

    def test_run_multi_host_json(self):
        import contextlib
        import io
        import json
        from unittest.mock import patch

        seen = []

        def fake_run_on_target(args, audit_only, versions, target, printer, multi):
            seen.append((target, multi, audit_only, versions))
            return {"host": target.host, "target": target.label(), "ok": True, "error": None}

        args = self._parse(["run", "-H", "1.2.3.4,5.6.7.8:2200", "-e", "docker", "--versions", "docker=27", "--json"])
        buf = io.StringIO()
        with patch("deploykit.cli._run_on_target", side_effect=fake_run_on_target), contextlib.redirect_stdout(buf):
            rc = cli._cmd_run(args)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertIsInstance(payload, list)
        self.assertEqual([x["target"] for x in payload], ["root@1.2.3.4:22", "root@5.6.7.8:2200"])
        self.assertEqual([t for t, *_ in seen], [Target("1.2.3.4"), Target("5.6.7.8", 2200)])
        self.assertTrue(all(multi for _, multi, _, _ in seen))
        self.assertEqual(seen[0][3], {"docker": "27"})

    def test_run_single_host_json_is_object(self):
        import contextlib
        import io
        import json
        from unittest.mock import patch

        args = self._parse(["audit", "-H", "1.2.3.4", "--json"])
        buf = io.StringIO()
        with patch(
            "deploykit.cli._run_on_target", return_value={"host": "1.2.3.4", "target": "root@1.2.3.4:22", "ok": True}
        ) as m, contextlib.redirect_stdout(buf):
            rc = cli._cmd_run(args, audit_only=True)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertIsInstance(payload, dict)
        self.assertTrue(payload["ok"])
        self.assertFalse(m.call_args.args[5])  # multi=False

    def test_run_partial_failure_and_summary(self):
        import contextlib
        import io
        from unittest.mock import patch

        results = [
            {"host": "1.2.3.4", "target": "root@1.2.3.4:22", "ok": True, "outcomes": [{"ok": True, "rolled_back": False}]},
            {"host": "5.6.7.8", "target": "root@5.6.7.8:22", "ok": False, "error": "连接失败", "outcomes": []},
        ]
        args = self._parse(["run", "-H", "1.2.3.4,5.6.7.8", "-e", "docker"])
        buf = io.StringIO()
        with patch("deploykit.cli._run_on_target", side_effect=results), contextlib.redirect_stdout(buf):
            rc = cli._cmd_run(args)
        self.assertEqual(rc, 1)
        out = buf.getvalue()
        self.assertIn("批量执行结果", out)
        self.assertIn("共 2 台：成功 1 / 失败 1", out)
        self.assertIn("连接失败", out)
        self.assertIn("部署 1/1", out)

    def test_run_rollback_option_passed(self):
        import contextlib
        import io
        from unittest.mock import patch

        captured = {}

        class FakeSession:
            def close(self):
                pass

        def fake_session(args, printer, json_mode=False):
            return FakeSession()

        def fake_detect(session):
            return SYSTEM

        def fake_run_deployers(ctx, ids):
            captured["rollback"] = ctx.options.get("rollback")
            return []

        args = self._parse(["run", "-H", "1.2.3.4", "-e", "docker", "--no-rollback", "--no-audit", "--json"])
        with patch("deploykit.cli._session_from_args", side_effect=fake_session), patch(
            "deploykit.cli.detect_system", side_effect=fake_detect
        ), patch("deploykit.cli.run_deployers", side_effect=fake_run_deployers), contextlib.redirect_stdout(io.StringIO()):
            rc = cli._cmd_run(args)
        self.assertEqual(rc, 0)
        self.assertIs(captured.get("rollback"), False)

    def test_run_bad_hosts(self):
        import contextlib
        import io
        from unittest.mock import patch

        args = self._parse(["run", "-H", "bad host!", "-e", "docker"])
        buf = io.StringIO()
        with patch("deploykit.cli._run_on_target") as m, contextlib.redirect_stdout(buf):
            rc = cli._cmd_run(args)
        self.assertEqual(rc, 1)
        m.assert_not_called()
        self.assertIn("主机", buf.getvalue())

    def test_run_invalid_version_rejected_before_connecting(self):
        import contextlib
        import io
        from unittest.mock import patch

        args = self._parse(["run", "-H", "1.2.3.4", "-e", "docker", "--versions", "docker=99"])
        buf = io.StringIO()
        with patch("deploykit.cli._run_on_target") as m, contextlib.redirect_stdout(buf):
            rc = cli._cmd_run(args)
        self.assertEqual(rc, 1)
        m.assert_not_called()
        self.assertIn("不支持的版本", buf.getvalue())

    def test_synctime_multi_host(self):
        import contextlib
        import io
        import json
        from unittest.mock import patch

        from deploykit.timesync import TimeSyncResult

        class FakeSession:
            closed = False

            def close(self):
                self.closed = True

        sessions = []

        def fake_session_for_target(args, target, printer, json_mode=False):
            s = FakeSession()
            s.target = target.label()
            sessions.append(s)
            return s

        fake = TimeSyncResult(
            target_epoch=1800000000,
            before_epoch=1800000010,
            after_epoch=1800000000,
            drift_before=10,
            drift_after=0,
            timezone="UTC",
            changed=True,
            hwclock="",
            ntp="",
        )
        args = self._parse(["synctime", "-H", "1.2.3.4,5.6.7.8", "--json", "--no-hwclock"])
        buf = io.StringIO()
        with patch("deploykit.cli._session_for_target", side_effect=fake_session_for_target), patch(
            "deploykit.cli.detect_system", return_value=SYSTEM
        ), patch("deploykit.cli.sync_server_time", return_value=fake) as m, contextlib.redirect_stdout(buf):
            rc = cli._cmd_synctime(args)
        self.assertEqual(rc, 0)
        payload = json.loads(buf.getvalue())
        self.assertIsInstance(payload, list)
        self.assertEqual([x["target"] for x in payload], ["root@1.2.3.4:22", "root@5.6.7.8:22"])
        self.assertTrue(all(x["ok"] for x in payload))
        self.assertTrue(all("服务器时间已同步" in x["detail"] for x in payload))
        self.assertEqual(m.call_count, 2)
        self.assertTrue(all(c.kwargs.get("write_hwclock") is False for c in m.call_args_list))
        self.assertTrue(all(s.closed for s in sessions))

    def test_synctime_connection_failure_continues(self):
        import contextlib
        import io
        import json
        from unittest.mock import patch

        class FakeSession:
            def close(self):
                pass

        calls = {"n": 0}

        def fake_session_for_target(args, target, printer, json_mode=False):
            calls["n"] += 1
            if target.host == "1.2.3.4":
                return None
            return FakeSession()

        from deploykit.timesync import TimeSyncResult

        fake = TimeSyncResult(
            target_epoch=1800000000,
            before_epoch=1800000000,
            after_epoch=1800000000,
            drift_before=0,
            drift_after=0,
            timezone="UTC",
            changed=False,
            hwclock="",
            ntp="",
        )
        args = self._parse(["synctime", "-H", "1.2.3.4,5.6.7.8", "--json"])
        buf = io.StringIO()
        with patch("deploykit.cli._session_for_target", side_effect=fake_session_for_target), patch(
            "deploykit.cli.detect_system", return_value=SYSTEM
        ), patch("deploykit.cli.sync_server_time", return_value=fake), contextlib.redirect_stdout(buf):
            rc = cli._cmd_synctime(args)
        self.assertEqual(rc, 1)
        payload = json.loads(buf.getvalue())
        self.assertEqual(payload[0]["error"], "连接失败")
        self.assertFalse(payload[0]["ok"])
        self.assertTrue(payload[1]["ok"])
        self.assertEqual(calls["n"], 2)


if __name__ == "__main__":
    unittest.main(verbosity=2)

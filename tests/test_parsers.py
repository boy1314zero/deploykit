"""解析与复查逻辑的单元测试（不依赖真实服务器）。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit.checks import FAIL, INFO, PASS, WARN
from deploykit.checks.firewall_audit import (
    FirewallAudit,
    parse_firewalld_list_all,
    parse_iptables_input,
    parse_ufw_status,
)
from deploykit.checks.port_audit import (
    PortAudit,
    parse_listening,
    parse_netstat_output,
    parse_ss_output,
)
from deploykit.checks.sshd_audit import SshdAudit, parse_sshd_config
from deploykit.deployers.base import DeployContext
from deploykit.ssh import CommandResult
from deploykit.system import SystemInfo

SYSTEM = SystemInfo("h", "Ubuntu 22.04", "ubuntu", "22.04", "debian", "apt", "systemd", "x86_64", "5.15")


class FakeSSH:
    user = "root"
    is_root = True

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.commands = []

    def run(self, cmd, sudo=False, check=True, quiet=False, timeout=1800):
        self.commands.append(cmd)
        for key, res in self.responses.items():
            if key in cmd:
                if callable(res):
                    res = res(cmd)
                return res if isinstance(res, CommandResult) else CommandResult(0, res or "")
        return CommandResult(0, "")


def make_ctx(ssh, options=None):
    return DeployContext(ssh=ssh, system=SYSTEM, options=options or {}, log=lambda *_: None)


SS_OUT = """tcp   LISTEN 0      4096         0.0.0.0:22           0.0.0.0:*    users:(("sshd",pid=812,fd=3))
tcp   LISTEN 0      4096            [::]:22              [::]:*    users:(("sshd",pid=812,fd=4))
tcp   LISTEN 0      80         127.0.0.1:3306           0.0.0.0:*    users:(("mysqld",pid=1001,fd=21))
tcp   LISTEN 0      511          0.0.0.0:80           0.0.0.0:*    users:(("nginx",pid=900,fd=6))
udp   UNCONN 0      0        127.0.0.53%lo:53           0.0.0.0:*    users:(("systemd-resolve",pid=400,fd=14))
tcp   LISTEN 0      128          0.0.0.0:6379         0.0.0.0:*    users:(("redis-server",pid=1200,fd=6))
tcp   LISTEN 0      128             [::]:2375              [::]:*    users:(("dockerd",pid=1300,fd=9))
"""

NETSTAT_OUT = """Active Internet connections (only servers)
Proto Recv-Q Send-Q Local Address           Foreign Address         State       PID/Program name
tcp        0      0 0.0.0.0:22              0.0.0.0:*               LISTEN      812/sshd
tcp        0      0 127.0.0.1:3306          0.0.0.0:*               LISTEN      1001/mysqld
tcp6       0      0 :::80                   :::*                    LISTEN      900/nginx
udp        0      0 0.0.0.0:11211           0.0.0.0:*                           1500/memcached
"""

UFW_OUT = """Status: active
Logging: on (low)
Default: deny (incoming), allow (outgoing), disabled (routed)
New profiles: skip

To                         Action      From
--                         ------      ----
22/tcp                     ALLOW IN    Anywhere
3306/tcp                   ALLOW IN    Anywhere
80,443/tcp                 ALLOW IN    Anywhere
22/tcp (v6)                ALLOW IN    Anywhere (v6)
"""

FWD_OUT = """public (active)
  target: default
  interfaces: eth0
  services: cockpit dhcpv6-client ssh
  ports: 80/tcp 6379/tcp
  forward: no
"""

SSHD_T = """port 22
permitrootlogin yes
passwordauthentication yes
pubkeyauthentication yes
maxauthtries 6
x11forwarding yes
permitemptypasswords no
kbdinteractiveauthentication yes
"""


class TestPortParsers(unittest.TestCase):
    def test_parse_ss(self):
        rows = parse_ss_output(SS_OUT)
        self.assertEqual(len(rows), 7)
        self.assertIn(("tcp", "0.0.0.0", 22, "sshd"), rows)
        self.assertIn(("tcp", "::", 22, "sshd"), rows)
        self.assertIn(("tcp", "127.0.0.1", 3306, "mysqld"), rows)
        self.assertIn(("udp", "127.0.0.53", 53, "systemd-resolve"), rows)
        self.assertIn(("tcp", "::", 2375, "dockerd"), rows)

    def test_parse_netstat(self):
        rows = parse_netstat_output(NETSTAT_OUT)
        self.assertIn(("tcp", "0.0.0.0", 22, "sshd"), rows)
        self.assertIn(("tcp", "127.0.0.1", 3306, "mysqld"), rows)
        self.assertIn(("tcp6", "::", 80, "nginx"), rows)
        self.assertIn(("udp", "0.0.0.0", 11211, "memcached"), rows)

    def test_parse_listening_autodetect(self):
        self.assertEqual(len(parse_listening(SS_OUT)), 7)
        self.assertEqual(len(parse_listening(NETSTAT_OUT)), 4)

    def test_port_audit_findings(self):
        ctx = make_ctx(FakeSSH({"ss -tulpnH": SS_OUT}))
        findings = PortAudit().run(ctx)
        by_item = {f.item: f for f in findings}
        # 6379 与 2375 对外暴露
        self.assertEqual(by_item["高危端口暴露: 6379"].level, FAIL)
        self.assertEqual(by_item["高危端口暴露: 2375"].level, FAIL)
        self.assertIn("dockerd", by_item["高危端口暴露: 2375"].detail)
        # 3306 仅本机监听
        self.assertIn("3306(MySQL/MariaDB)", by_item["敏感端口仅本机监听"].detail)
        self.assertEqual(by_item["敏感端口仅本机监听"].level, PASS)
        # 对外端口清单
        info = by_item["对外监听端口"]
        self.assertEqual(info.level, INFO)
        self.assertIn("22/tcp(sshd)", info.detail)
        self.assertIn("80/tcp(nginx)", info.detail)
        self.assertNotIn("3306", info.detail)

    def test_port_audit_no_ss(self):
        ctx = make_ctx(FakeSSH({}))
        findings = PortAudit().run(ctx)
        self.assertEqual(findings[0].level, FAIL)

    def test_port_audit_netstat_fallback(self):
        ssh = FakeSSH({"ss -tulpnH": lambda cmd: NETSTAT_OUT if "netstat -tulpn" in cmd else CommandResult(127, "")})
        findings = PortAudit().run(make_ctx(ssh))
        items = {f.item: f for f in findings}
        self.assertEqual(items["高危端口暴露: 11211"].level, FAIL)


class TestSshdAudit(unittest.TestCase):
    def test_parse_config(self):
        cfg = parse_sshd_config(SSHD_T)
        self.assertEqual(cfg["permitrootlogin"], ["yes"])
        self.assertEqual(cfg["port"], ["22"])

    def test_weak_config(self):
        ssh = FakeSSH({"sshd -T": SSHD_T, "systemctl is-active fail2ban": "inactive"})
        ctx = make_ctx(ssh)
        findings = SshdAudit().run(ctx)
        by_item = {f.item: f for f in findings}
        self.assertEqual(by_item["root 登录"].level, WARN)
        self.assertEqual(by_item["密码登录"].level, WARN)
        self.assertEqual(by_item["认证重试次数"].level, WARN)
        self.assertEqual(by_item["X11 转发"].level, INFO)
        self.assertEqual(by_item["公钥认证"].level, PASS)
        self.assertEqual(by_item["Fail2ban"].level, INFO)
        self.assertEqual(ctx.options["ssh_port"], 22)

    def test_hardened_config(self):
        hardened = """port 2222
permitrootlogin prohibit-password
passwordauthentication no
pubkeyauthentication yes
maxauthtries 3
x11forwarding no
permitemptypasswords no
"""
        ssh = FakeSSH({"sshd -T": hardened, "systemctl is-active fail2ban": "active"})
        ctx = make_ctx(ssh)
        findings = SshdAudit().run(ctx)
        levels = {f.item: f.level for f in findings}
        self.assertEqual(levels["root 登录"], PASS)
        self.assertEqual(levels["密码登录"], PASS)
        self.assertEqual(levels["SSH 端口"], PASS)
        self.assertEqual(levels["Fail2ban"], PASS)
        self.assertEqual(ctx.options["ssh_port"], 2222)
        self.assertFalse(any(f.level in (WARN, FAIL) for f in findings))

    def test_empty_password(self):
        cfg = "port 22\npermitemptypasswords yes\n"
        ssh = FakeSSH({"sshd -T": cfg})
        findings = SshdAudit().run(make_ctx(ssh))
        self.assertTrue(any(f.item == "空密码登录" and f.level == FAIL for f in findings))


class TestFirewallAudit(unittest.TestCase):
    def test_ufw_parse(self):
        info = parse_ufw_status(UFW_OUT)
        self.assertEqual(info["default_incoming"], "deny")
        specs = [s for s, _ in info["allowed"]]
        self.assertIn("22/tcp", specs)
        self.assertIn("22/tcp (v6)", specs)

    def test_ufw_audit(self):
        ssh = FakeSSH({"ufw status verbose": UFW_OUT})
        findings = FirewallAudit().run(make_ctx(ssh, {"ssh_port": 22}))
        levels = {f.item: f.level for f in findings}
        self.assertEqual(levels["防火墙"], PASS)
        self.assertEqual(levels["默认入站策略"], PASS)
        self.assertEqual(levels["SSH 放行"], PASS)
        self.assertEqual(levels["防火墙放行敏感端口"], WARN)

    def test_ufw_missing_ssh_rule(self):
        out = "Status: active\nDefault: deny (incoming), allow (outgoing)\n\nTo Action From\n-- ---- ----\n80/tcp ALLOW IN Anywhere\n"
        ssh = FakeSSH({"ufw status verbose": out})
        findings = FirewallAudit().run(make_ctx(ssh, {"ssh_port": 22}))
        levels = {f.item: f.level for f in findings}
        self.assertEqual(levels["SSH 放行"], FAIL)

    def test_firewalld(self):
        ssh = FakeSSH({"firewall-cmd --state": "running\n", "firewall-cmd --list-all": FWD_OUT})
        info = parse_firewalld_list_all(FWD_OUT)
        self.assertEqual(info["zone"], "public")
        self.assertIn("ssh", info["services"])
        findings = FirewallAudit().run(make_ctx(ssh, {"ssh_port": 22}))
        levels = {f.item: f.level for f in findings}
        self.assertEqual(levels["防火墙"], PASS)
        self.assertEqual(levels["SSH 放行"], PASS)
        self.assertEqual(levels["防火墙放行敏感端口"], WARN)

    def test_iptables_accept_no_rules(self):
        out = "-P INPUT ACCEPT\n-P FORWARD ACCEPT\n-P OUTPUT ACCEPT\n"
        ssh = FakeSSH({"iptables -S INPUT": out})
        info = parse_iptables_input(out)
        self.assertEqual(info["policy"], "ACCEPT")
        self.assertEqual(info["rules"], [])
        findings = FirewallAudit().run(make_ctx(ssh, {"ssh_port": 22}))
        self.assertEqual(findings[0].level, WARN)
        self.assertIn("直接暴露", findings[0].detail)

    def test_no_firewall(self):
        ssh = FakeSSH({})
        findings = FirewallAudit().run(make_ctx(ssh, {"ssh_port": 22}))
        self.assertEqual(findings[0].level, FAIL)


class TestMisc(unittest.TestCase):
    def test_parse_ports(self):
        from deploykit.cli import _parse_ports

        self.assertEqual(_parse_ports("80, 443，8080 abc 99999"), [80, 443, 8080])
        self.assertEqual(_parse_ports(""), [])

    def test_rule_ports(self):
        from deploykit.checks.firewall_audit import _rule_ports

        self.assertEqual(_rule_ports("80,443/tcp"), ([80, 443], "tcp"))
        self.assertEqual(_rule_ports("22/tcp (v6)"), ([22], "tcp"))
        self.assertEqual(_rule_ports("Nginx Full"), ([], "Nginx Full"))


if __name__ == "__main__":
    unittest.main(verbosity=2)

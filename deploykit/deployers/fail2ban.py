"""Fail2ban SSH 防暴力破解。"""

from __future__ import annotations

from .base import (
    DeployContext,
    Deployer,
    cmd_version,
    enable_service,
    has_command,
    pkg_install,
    register_deployer,
    try_install,
)

JAIL_LOCAL = """# 由 DeployKit 生成
[DEFAULT]
bantime = 1h
findtime = 10m
maxretry = 5
ignoreip = 127.0.0.1/8 ::1

[sshd]
enabled = true
port = {port}
"""


@register_deployer
class Fail2banDeployer(Deployer):
    id = "fail2ban"
    name = "Fail2ban SSH 防暴力破解"
    description = "安装并启用 fail2ban，写入 sshd jail（5 次失败封禁 1 小时）"
    order = 70
    service_units = ("fail2ban",)
    managed_files = ("/etc/fail2ban/jail.local",)

    def detect(self, ctx: DeployContext):
        if not has_command(ctx.ssh, "fail2ban-client"):
            return None
        return cmd_version(ctx.ssh, "fail2ban-client --version 2>&1")

    def deploy(self, ctx: DeployContext) -> None:
        s = ctx.ssh
        if not self.detect(ctx):
            if ctx.system.family == "rhel":
                try_install(ctx, ["epel-release"])
            pkg_install(ctx, ["fail2ban"])
        port = ctx.options.get("ssh_port") or 22
        existing = s.read_file("/etc/fail2ban/jail.local", sudo=True)
        if existing and existing.strip():
            ctx.log("检测到已有 /etc/fail2ban/jail.local，保持不变")
        else:
            s.write_file("/etc/fail2ban/jail.local", JAIL_LOCAL.format(port=port), mode="0644", sudo=True)
            ctx.log("已写入 /etc/fail2ban/jail.local（sshd: 10 分钟内失败 5 次封禁 1 小时）")
        enable_service(ctx, "fail2ban")
        if ctx.system.init == "systemd":
            s.run("systemctl restart fail2ban", sudo=True, check=False, quiet=True, timeout=60)
        st = s.run("fail2ban-client status sshd 2>/dev/null", check=False, quiet=True, timeout=60)
        if st.rc == 0:
            ctx.log("Fail2ban 已启用，sshd 防护生效")
        else:
            ctx.log("Fail2ban 已安装并启动，但 sshd jail 尚未生效（可稍后用 fail2ban-client status sshd 检查）")

"""SSH 服务配置复查。"""

from __future__ import annotations

import re

from .base import FAIL, INFO, PASS, WARN, Auditor, Finding, register_auditor
from ..deployers.base import DeployContext


def parse_sshd_config(text: str) -> dict[str, list[str]]:
    """解析 sshd -T 或 sshd_config 文本，key 统一小写，value 保留顺序。"""
    cfg: dict[str, list[str]] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        m = re.match(r"^([A-Za-z][A-Za-z0-9]*)\s*(?:=|\s)\s*(.+)$", line)
        if not m:
            continue
        key = m.group(1).lower()
        val = m.group(2).strip()
        if key == "include" or not val:
            continue
        cfg.setdefault(key, []).append(val)
    return cfg


def _first(cfg: dict[str, list[str]], key: str, default: str = "") -> str:
    vals = cfg.get(key)
    return vals[0].strip() if vals else default


@register_auditor
class SshdAudit(Auditor):
    id = "sshd"
    name = "SSH 登录配置"
    description = "检查 root 登录、密码登录、认证重试次数、公钥认证与 fail2ban"
    order = 20

    def _effective_config(self, ctx: DeployContext):
        s = ctx.ssh
        res = s.run("sshd -T 2>/dev/null || /usr/sbin/sshd -T 2>/dev/null", sudo=True, check=False, quiet=True, timeout=30)
        if res.rc == 0 and res.out.strip():
            return parse_sshd_config(res.out), "sshd -T"
        res = s.run(
            "cat /etc/ssh/sshd_config 2>/dev/null; echo; cat /etc/ssh/sshd_config.d/*.conf 2>/dev/null",
            sudo=True,
            check=False,
            quiet=True,
            timeout=30,
        )
        return parse_sshd_config(res.out or ""), "sshd_config 文件"

    def run(self, ctx: DeployContext) -> list[Finding]:
        s = ctx.ssh
        cfg, source = self._effective_config(ctx)
        findings: list[Finding] = []

        if not cfg:
            return [
                Finding(
                    WARN,
                    "SSH 配置读取",
                    "未能读取 sshd 生效配置（未安装 sshd 或权限不足）",
                    "确认 /etc/ssh/sshd_config 可读，或使用 root / sudo 权限复查",
                    self.id,
                )
            ]

        port_s = _first(cfg, "port", "22")
        try:
            port = int(port_s)
        except ValueError:
            port = 22
        ctx.options["ssh_port"] = port
        if port == 22:
            findings.append(Finding(INFO, "SSH 端口", f"监听默认端口 22（配置来源: {source}）", "可选：改用非标端口可减少扫描噪音，但无法替代密钥登录与防火墙", self.id))
        else:
            findings.append(Finding(PASS, "SSH 端口", f"使用非默认端口 {port}（配置来源: {source}）", "", self.id))

        # PermitRootLogin
        prl = _first(cfg, "permitrootlogin", "prohibit-password").lower()
        if prl == "no":
            findings.append(Finding(PASS, "root 登录", "PermitRootLogin no（禁止 root 直接登录）", "", self.id))
        elif prl in ("prohibit-password", "without-password"):
            findings.append(Finding(PASS, "root 登录", "PermitRootLogin prohibit-password（root 仅允许密钥登录）", "", self.id))
        elif prl == "forced-commands-only":
            findings.append(Finding(PASS, "root 登录", "PermitRootLogin forced-commands-only", "", self.id))
        else:
            findings.append(
                Finding(
                    WARN,
                    "root 登录",
                    "PermitRootLogin yes（允许 root 密码登录）",
                    "改为 prohibit-password（仅密钥）或 no（改用普通用户 + sudo）",
                    self.id,
                )
            )

        # PasswordAuthentication
        pwd_auth = _first(cfg, "passwordauthentication", "yes").lower()
        if pwd_auth == "no":
            findings.append(Finding(PASS, "密码登录", "PasswordAuthentication no（仅允许密钥登录）", "", self.id))
        else:
            findings.append(
                Finding(
                    WARN,
                    "密码登录",
                    "PasswordAuthentication yes（仍允许密码登录，存在被爆破风险）",
                    "先确认已配置公钥并验证可登录，再改为 no；加固步骤可自动完成",
                    self.id,
                )
            )

        # PermitEmptyPasswords
        if _first(cfg, "permitemptypasswords", "no").lower() == "yes":
            findings.append(Finding(FAIL, "空密码登录", "PermitEmptyPasswords yes（允许空密码登录）", "立即改为 no 并重载 sshd", self.id))

        # PubkeyAuthentication
        if _first(cfg, "pubkeyauthentication", "yes").lower() != "yes":
            findings.append(
                Finding(WARN, "公钥认证", "PubkeyAuthentication 未启用", "设为 yes，确保关闭密码登录后仍可用密钥登录", self.id)
            )
        else:
            findings.append(Finding(PASS, "公钥认证", "PubkeyAuthentication yes", "", self.id))

        # MaxAuthTries
        mat = _first(cfg, "maxauthtries", "6")
        try:
            mat_n = int(mat)
        except ValueError:
            mat_n = 6
        if mat_n > 4:
            findings.append(
                Finding(WARN, "认证重试次数", f"MaxAuthTries {mat_n}（偏宽松）", "建议设为 4 或更低，减少暴力破解尝试空间", self.id)
            )
        else:
            findings.append(Finding(PASS, "认证重试次数", f"MaxAuthTries {mat_n}", "", self.id))

        # X11Forwarding
        if _first(cfg, "x11forwarding", "no").lower() == "yes":
            findings.append(Finding(INFO, "X11 转发", "X11Forwarding yes（服务器一般不需要）", "建议设为 no", self.id))

        # fail2ban
        fb = s.run("systemctl is-active fail2ban 2>/dev/null", check=False, quiet=True, timeout=30)
        if fb.out.strip() == "active":
            findings.append(Finding(PASS, "Fail2ban", "fail2ban 正在运行", "", self.id))
        else:
            findings.append(
                Finding(INFO, "Fail2ban", "未检测到运行中的 fail2ban", "可选：安装 fail2ban 自动封禁多次失败的来源 IP", self.id)
            )

        return findings

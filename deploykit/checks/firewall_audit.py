"""防火墙状态复查：ufw / firewalld / iptables。"""

from __future__ import annotations

import re

from .base import FAIL, INFO, PASS, WARN, Auditor, Finding, register_auditor
from .port_audit import RISKY_PORTS
from ..deployers.base import DeployContext


def parse_ufw_status(text: str) -> dict | None:
    if "Status: active" not in text:
        return None
    info: dict = {"default_incoming": "", "allowed": [], "raw": text}
    m = re.search(r"Default:\s*(\w+)\s*\(incoming\)", text)
    if m:
        info["default_incoming"] = m.group(1)
    for line in text.splitlines():
        m = re.match(r"^\s*(.+?)\s+ALLOW\s+IN\s+(\S+)", line)
        if m:
            spec = m.group(1).strip()
            src = m.group(2).strip()
            info["allowed"].append((spec, src))
    return info


def _rule_ports(spec: str) -> tuple[list[int], str]:
    """从 ufw 规则中解析端口号；返回 (端口列表, 说明/配置名)。"""
    clean = spec.replace("(v6)", "").strip()
    m = re.match(r"^([\d,]+)(?:/(tcp|udp))?$", clean)
    if m:
        return [int(x) for x in m.group(1).split(",") if x.isdigit()], (m.group(2) or "any")
    return [], clean


def parse_firewalld_list_all(text: str) -> dict:
    info: dict = {"zone": "", "services": [], "ports": [], "target": "", "raw": text}
    first = text.strip().splitlines()[0] if text.strip() else ""
    info["zone"] = first.split()[0] if first else ""
    m = re.search(r"^\s*services:\s*(.*)$", text, re.M)
    if m:
        info["services"] = m.group(1).split()
    m = re.search(r"^\s*ports:\s*(.*)$", text, re.M)
    if m:
        info["ports"] = m.group(1).split()
    m = re.search(r"^\s*target:\s*(\S+)", text, re.M)
    if m:
        info["target"] = m.group(1)
    return info


def parse_iptables_input(text: str) -> dict:
    policy = ""
    rules = []
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("-P INPUT"):
            policy = line.split()[-1]
        elif line.startswith("-A INPUT"):
            rules.append(line)
    return {"policy": policy, "rules": rules}


@register_auditor
class FirewallAudit(Auditor):
    id = "firewall"
    name = "防火墙与入站策略"
    description = "检查 ufw / firewalld / iptables 是否生效、默认策略以及 SSH 放行情况"
    order = 30

    def _probe_ufw(self, ctx: DeployContext):
        res = ctx.ssh.run("ufw status verbose 2>/dev/null", sudo=True, check=False, quiet=True, timeout=30)
        return parse_ufw_status(res.out or "")

    def _probe_firewalld(self, ctx: DeployContext):
        s = ctx.ssh
        st = s.run("firewall-cmd --state 2>/dev/null", sudo=True, check=False, quiet=True, timeout=30)
        if st.out.strip() != "running":
            return None
        res = s.run("firewall-cmd --list-all 2>/dev/null", sudo=True, check=False, quiet=True, timeout=30)
        return parse_firewalld_list_all(res.out or "")

    def _probe_iptables(self, ctx: DeployContext):
        res = ctx.ssh.run("iptables -S INPUT 2>/dev/null", sudo=True, check=False, quiet=True, timeout=30)
        info = parse_iptables_input(res.out or "")
        if not info["policy"] and not info["rules"]:
            return None
        return info

    def run(self, ctx: DeployContext) -> list[Finding]:
        ssh_port = int(ctx.options.get("ssh_port") or 22)
        findings: list[Finding] = []

        ufw = self._probe_ufw(ctx)
        fwd = None if ufw else self._probe_firewalld(ctx)
        ipt = None if (ufw or fwd) else self._probe_iptables(ctx)

        if ufw:
            findings.append(Finding(PASS, "防火墙", "ufw 已启用", "", self.id))
            di = ufw["default_incoming"]
            if di in ("deny", "reject"):
                findings.append(Finding(PASS, "默认入站策略", f"ufw 默认入站: {di}（仅放行白名单）", "", self.id))
            else:
                findings.append(
                    Finding(WARN, "默认入站策略", f"ufw 默认入站策略为 {di}，未放行端口也可进入", "执行 ufw default deny incoming", self.id)
                )

            ports: set[int] = set()
            names: list[str] = []
            for spec, src in ufw["allowed"]:
                nums, tag = _rule_ports(spec)
                ports.update(nums)
                if not nums:
                    names.append(tag)
                # 只关注 Anywhere 来源（对公网开放）
            ssh_ok = ssh_port in ports or any(n.lower() == "openssh" for n in names)
            if ssh_ok:
                findings.append(Finding(PASS, "SSH 放行", f"SSH 端口 {ssh_port} 已放行", "", self.id))
            else:
                findings.append(
                    Finding(
                        FAIL,
                        "SSH 放行",
                        f"ufw 已启用但未发现 SSH 端口 {ssh_port} 的放行规则",
                        f"执行 ufw allow {ssh_port}/tcp（放行后再启用/重载，避免断连）",
                        self.id,
                    )
                )
            risky_allowed = sorted(p for p in ports if p in RISKY_PORTS)
            if risky_allowed:
                desc = ", ".join(f"{p}({RISKY_PORTS[p]})" for p in risky_allowed)
                findings.append(
                    Finding(
                        WARN,
                        "防火墙放行敏感端口",
                        f"ufw 放行了敏感端口: {desc}",
                        "如非必要，删除对应规则或限定来源 IP（ufw allow from x.x.x.x to any port N）",
                        self.id,
                    )
                )
            all_desc = ", ".join([s for s, _ in ufw["allowed"]]) or "无"
            findings.append(Finding(INFO, "ufw 放行规则", all_desc, "", self.id))
            return findings

        if fwd:
            zone = fwd["zone"] or "default"
            findings.append(Finding(PASS, "防火墙", f"firewalld 运行中（zone: {zone}）", "", self.id))
            ssh_ok = "ssh" in fwd["services"] or f"{ssh_port}/tcp" in fwd["ports"] or str(ssh_port) in fwd["ports"]
            if ssh_ok:
                findings.append(Finding(PASS, "SSH 放行", f"SSH 端口 {ssh_port} 已放行", "", self.id))
            else:
                findings.append(
                    Finding(
                        FAIL,
                        "SSH 放行",
                        f"firewalld 当前 zone 未放行 SSH（端口 {ssh_port}）",
                        f"firewall-cmd --permanent --add-service=ssh && firewall-cmd --reload",
                        self.id,
                    )
                )
            ports: set[int] = set()
            for spec in fwd["ports"]:
                nums, _ = _rule_ports(spec)
                ports.update(nums)
            risky_allowed = sorted(p for p in ports if p in RISKY_PORTS)
            if risky_allowed:
                desc = ", ".join(f"{p}({RISKY_PORTS[p]})" for p in risky_allowed)
                findings.append(
                    Finding(
                        WARN,
                        "防火墙放行敏感端口",
                        f"firewalld 放行了敏感端口: {desc}",
                        "如非必要，移除对应端口或使用 rich rule 限制来源",
                        self.id,
                    )
                )
            desc = "服务: " + (", ".join(fwd["services"]) or "无") + "；端口: " + (", ".join(fwd["ports"]) or "无")
            findings.append(Finding(INFO, "firewalld 放行规则", desc, "", self.id))
            return findings

        if ipt:
            policy = ipt["policy"] or "未知"
            n = len(ipt["rules"])
            if policy in ("DROP", "REJECT"):
                findings.append(Finding(PASS, "防火墙", f"iptables INPUT 默认策略 {policy}（{n} 条规则）", "", self.id))
                findings.append(Finding(INFO, "说明", "未安装 ufw/firewalld，当前由 iptables 规则防护；请人工确认 SSH 与业务端口已放行", "", self.id))
            elif n == 0:
                findings.append(
                    Finding(
                        WARN,
                        "防火墙",
                        f"iptables INPUT 默认策略 {policy} 且没有任何规则，所有端口直接暴露",
                        "启用 ufw 或 firewalld（加固步骤可自动完成），或手工配置 INPUT DROP + 放行 SSH",
                        self.id,
                    )
                )
            else:
                findings.append(
                    Finding(
                        WARN,
                        "防火墙",
                        f"iptables INPUT 默认策略 {policy}，存在 {n} 条规则",
                        "建议切换到 ufw/firewalld 统一管理，或人工复核规则是否覆盖全部入站流量",
                        self.id,
                    )
                )
            return findings

        findings.append(
            Finding(
                FAIL,
                "防火墙",
                "未检测到生效的防火墙（ufw / firewalld / iptables 均未启用）",
                "启用防火墙并默认拒绝入站，仅放行 SSH 与业务端口（加固步骤可自动完成）",
                self.id,
            )
        )
        return findings

"""端口监听复查：对外暴露面 + 高危端口识别。"""

from __future__ import annotations

import re

from .base import FAIL, INFO, PASS, WARN, Auditor, Finding, register_auditor
from ..deployers.base import DeployContext

# 常见的高危/敏感服务端口：一旦对外监听即视为风险
RISKY_PORTS: dict[int, str] = {
    21: "FTP",
    23: "Telnet",
    139: "NetBIOS",
    445: "SMB",
    1433: "MSSQL",
    1521: "Oracle",
    2375: "Docker API (明文)",
    2376: "Docker API (TLS)",
    3306: "MySQL/MariaDB",
    3389: "RDP",
    5432: "PostgreSQL",
    5672: "RabbitMQ AMQP",
    5900: "VNC",
    5984: "CouchDB",
    6379: "Redis",
    8500: "Consul",
    9200: "Elasticsearch HTTP",
    9300: "Elasticsearch 传输",
    10250: "Kubelet API",
    11211: "Memcached",
    15672: "RabbitMQ 管理台",
    2181: "ZooKeeper",
    27017: "MongoDB",
    27018: "MongoDB",
}


def _is_loopback(addr: str) -> bool:
    if addr in ("::1", "localhost", "ip6-localhost"):
        return True
    if addr.startswith("127."):
        return True
    if addr.startswith("::ffff:127."):
        return True
    return False


def _clean_addr(addr: str) -> str:
    addr = addr.strip()
    if addr.startswith("[") and addr.endswith("]"):
        addr = addr[1:-1]
    return addr.split("%", 1)[0]


def parse_ss_output(text: str) -> list[tuple[str, str, int, str]]:
    """解析 `ss -tulpnH`，返回 [(proto, addr, port, process)]。"""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 5:
            continue
        proto = parts[0]
        if proto not in ("tcp", "udp", "tcp6", "udp6"):
            continue
        local = parts[4]
        if ":" not in local:
            continue
        addr, _, port_s = local.rpartition(":")
        if not port_s.isdigit():
            continue
        proc = ""
        m = re.search(r'users:\(\("([^"]+)"', line)
        if m:
            proc = m.group(1)
        rows.append((proto, _clean_addr(addr), int(port_s), proc))
    return rows


def parse_netstat_output(text: str) -> list[tuple[str, str, int, str]]:
    """解析 `netstat -tulpn`，返回 [(proto, addr, port, process)]。"""
    rows = []
    for line in text.splitlines():
        parts = line.split()
        if len(parts) < 6:
            continue
        proto = parts[0]
        if proto not in ("tcp", "udp", "tcp6", "udp6"):
            continue
        local = parts[3]
        if ":" not in local:
            continue
        addr, _, port_s = local.rpartition(":")
        if not port_s.isdigit():
            continue
        proc = ""
        last = parts[-1]
        if "/" in last:
            proc = last.split("/", 1)[1]
        rows.append((proto, _clean_addr(addr), int(port_s), proc))
    return rows


def parse_listening(text: str) -> list[tuple[str, str, int, str]]:
    if "users:" in text or re.search(r"^\s*(tcp|udp)\s+(LISTEN|UNCONN)", text, re.M):
        return parse_ss_output(text)
    return parse_netstat_output(text)


@register_auditor
class PortAudit(Auditor):
    id = "ports"
    name = "监听端口与暴露面"
    description = "枚举监听端口，识别对外暴露的高危服务端口"
    order = 10

    def run(self, ctx: DeployContext) -> list[Finding]:
        s = ctx.ssh
        res = s.run(
            "ss -tulpnH 2>/dev/null || netstat -tulpn 2>/dev/null",
            sudo=True,
            check=False,
            quiet=True,
            timeout=60,
        )
        rows = parse_listening(res.out or "")
        findings: list[Finding] = []
        if not rows:
            return [
                Finding(
                    FAIL,
                    "端口采集",
                    "无法获取监听端口列表（ss / netstat 均不可用或权限不足）",
                    "安装 iproute2（ss）或 net-tools（netstat）后重新复查",
                    self.id,
                )
            ]

        public: dict[tuple[int, str], set[str]] = {}
        public_proc: dict[tuple[int, str], set[str]] = {}
        local_only: dict[int, set[str]] = {}
        for proto, addr, port, proc in rows:
            proto_base = proto[:3]  # tcp / udp
            if _is_loopback(addr):
                local_only.setdefault(port, set()).add(proc or "?")
            else:
                key = (port, proto_base)
                public.setdefault(key, set()).add(addr)
                if proc:
                    public_proc.setdefault(key, set()).add(proc)

        # 1) 高危端口对外暴露
        risky_public = sorted({p for (p, _) in public if p in RISKY_PORTS})
        for port in risky_public:
            protos = sorted({pr for (p, pr) in public if p == port})
            addrs = sorted(set().union(*[public[(port, pr)] for pr in protos]))
            procs = sorted(set().union(*[public_proc.get((port, pr), set()) for pr in protos]))
            svc = RISKY_PORTS[port]
            detail = f"{svc} 端口 {port}/{','.join(protos)} 对外监听（{', '.join(addrs)}）"
            if procs:
                detail += f"，进程 {'/'.join(procs)}"
            advice = (
                "改为仅监听 127.0.0.1（如 bind-address / bind 127.0.0.1），或用防火墙限制来源 IP"
                if port != 2375
                else "Docker API 明文端口极度危险，立即移除 -H tcp://0.0.0.0:2375 或改为 TLS+鉴权"
            )
            findings.append(Finding(FAIL, f"高危端口暴露: {port}", detail, advice, self.id))

        # 2) 对外监听端口清单
        exposed = sorted(public.keys(), key=lambda k: (k[0], k[1]))
        if exposed:
            desc = ", ".join(
                f"{port}/{proto}" + (f"({','.join(sorted(public_proc.get((port, proto), set())))})" if public_proc.get((port, proto)) else "")
                for port, proto in exposed
            )
            findings.append(Finding(INFO, "对外监听端口", f"共 {len(exposed)} 个: {desc}", "", self.id))
            if len(exposed) > 12:
                findings.append(
                    Finding(
                        WARN,
                        "暴露端口数量",
                        f"对外监听端口达 {len(exposed)} 个，攻击面偏大",
                        "收敛非必要端口：服务改监听 127.0.0.1，防火墙默认拒绝入站",
                        self.id,
                    )
                )
        else:
            findings.append(Finding(PASS, "对外监听端口", "未发现对外监听的端口", "", self.id))

        # 3) 敏感端口仅本机监听
        risky_local = sorted(p for p in local_only if p in RISKY_PORTS and p not in risky_public)
        if risky_local:
            desc = ", ".join(f"{p}({RISKY_PORTS[p]})" for p in risky_local)
            findings.append(Finding(PASS, "敏感端口仅本机监听", desc, "", self.id))

        return findings

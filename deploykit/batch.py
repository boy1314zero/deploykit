"""批量主机：目标解析与格式化（CLI / GUI 共用）。

主机清单格式（每行一个，空行与 # 开头为注释）：
    host
    host:port
    user@host
    user@host:port
"""

from __future__ import annotations

import re
from dataclasses import dataclass

HOST_RE = re.compile(r"^[A-Za-z0-9]([A-Za-z0-9_.-]{0,251}[A-Za-z0-9])?$")
USER_RE = re.compile(r"^[A-Za-z0-9_.-]{1,64}$")
MAX_TARGETS = 100


@dataclass(frozen=True)
class Target:
    host: str
    port: int = 0  # 0 表示沿用默认端口
    user: str = ""  # 空表示沿用默认用户

    def label(self, default_user: str = "root", default_port: int = 22) -> str:
        return f"{self.user or default_user}@{self.host}:{self.port or default_port}"


def parse_target_line(raw: str, *, lineno: int = 0) -> Target:
    """解析单行目标：host / host:port / user@host / user@host:port。"""
    where = f"第 {lineno} 行" if lineno else "主机"
    text = (raw or "").strip()
    if not text:
        raise ValueError(f"{where}: 主机不能为空")
    if any(ch.isspace() for ch in text):
        raise ValueError(f"{where}: 主机不能包含空白字符: {text!r}")
    user = ""
    if "@" in text:
        user, text = text.rsplit("@", 1)
        if not USER_RE.match(user):
            raise ValueError(f"{where}: 用户名不合法: {user!r}")
    port = 0
    if ":" in text:
        host_part, port_s = text.rsplit(":", 1)
        if not port_s.isdigit():
            raise ValueError(f"{where}: 端口不合法: {text!r}（仅支持 IPv4 / 域名，格式 host:port）")
        port = int(port_s)
        if not (1 <= port <= 65535):
            raise ValueError(f"{where}: 端口超出范围: {port}")
        text = host_part
    host = text.strip()
    if not host or not HOST_RE.match(host) or ".." in host:
        raise ValueError(f"{where}: 主机名不合法: {raw!r}")
    return Target(host=host, port=port, user=user)


def parse_targets(text: str) -> list[Target]:
    """解析多行主机清单，去重并保持顺序。"""
    out: list[Target] = []
    seen: set[tuple[str, str, int]] = set()
    for lineno, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        t = parse_target_line(line, lineno=lineno)
        key = (t.user.lower(), t.host.lower(), t.port)
        if key in seen:
            continue
        seen.add(key)
        out.append(t)
    if not out:
        raise ValueError("主机清单为空（每行一个: host 或 user@host:port）")
    if len(out) > MAX_TARGETS:
        raise ValueError(f"主机数量过多（{len(out)} > {MAX_TARGETS}），请分批执行")
    return out


def parse_hosts_text(host_arg: str, hosts_file_text: str = "") -> list[Target]:
    """合并 -H 参数（逗号分隔）与清单文件文本。"""
    chunks: list[str] = []
    if hosts_file_text:
        chunks.append(hosts_file_text)
    if host_arg:
        chunks.append("\n".join(x.strip() for x in host_arg.split(",") if x.strip()))
    text = "\n".join(chunks)
    if not text.strip():
        raise ValueError("请通过 -H 或 --hosts-file 指定至少一台主机")
    return parse_targets(text)

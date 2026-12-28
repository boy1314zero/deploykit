"""GUI 服务端安全辅助：Host 请求头校验（防 DNS rebinding / 跨站访问本地接口）。"""

from __future__ import annotations

import ipaddress

_LOOPBACK = {"127.0.0.1", "localhost", "::1"}
_WILDCARD_BINDS = {"", "0.0.0.0", "::", "*"}


def _parse_host(value: str) -> str | None:
    """从 Host 头中取出主机名（去掉端口与 IPv6 方括号），格式非法返回 None。"""
    raw = (value or "").strip().lower()
    if not raw:
        return None
    if raw.startswith("["):
        end = raw.find("]")
        if end <= 1:
            return None
        host = raw[1:end]
        rest = raw[end + 1 :]
        if rest:
            if not rest.startswith(":"):
                return None
            port = rest[1:]
            if not port.isdigit():
                return None
        return host
    if raw.count(":") == 1:
        host, _, port = raw.partition(":")
        if not port.isdigit():
            return None
        return host or None
    if raw.count(":") > 1:
        # 未加方括号的裸 IPv6 字面量（非标准但部分客户端会发）
        try:
            ipaddress.ip_address(raw)
        except ValueError:
            return None
        return raw
    return raw


def host_allowed(host_header: str, bind_host: str = "") -> bool:
    """校验 Host 头是否允许访问本地 GUI 服务。

    规则：
    - 始终允许回环地址（127.0.0.1 / localhost / ::1，可带端口）；
    - 指定了具体监听地址（如 192.168.1.10）时，只额外允许该地址本身；
    - 监听通配地址（0.0.0.0 / :: / 空）时，只额外允许 IP 字面量（拒绝域名，
      防止外部域名解析到本机后通过 DNS rebinding 读取本地接口）。
    """
    host = _parse_host(host_header)
    if not host:
        return False
    host = host.rstrip(".")
    if not host:
        return False
    if host in _LOOPBACK:
        return True
    bind = (bind_host or "").strip().strip("[]").lower()
    if bind in _WILDCARD_BINDS:
        try:
            ip = ipaddress.ip_address(host)
        except ValueError:
            return False
        return not (ip.is_unspecified or ip.is_multicast)
    return host == bind

"""远端系统信息探测。"""

from __future__ import annotations

from dataclasses import dataclass

from .ssh import SSHSession

_DEBIAN_IDS = {"ubuntu", "debian", "linuxmint", "raspbian", "kali", "deepin", "uos"}
_RHEL_IDS = {
    "centos", "rhel", "redhat", "rocky", "almalinux", "fedora", "anolis",
    "openEuler", "openeuler", "kylin", "tencentos", "oracle", "ol", "amzn",
}
_SUSE_IDS = {"suse", "opensuse", "opensuse-leap", "opensuse-tumbleweed", "sles"}


@dataclass
class SystemInfo:
    hostname: str
    os_name: str
    distro_id: str
    version_id: str
    family: str  # debian | rhel | suse | unknown
    pkg: str  # apt | dnf | yum | zypper | unknown
    init: str  # systemd | other
    arch: str
    kernel: str

    def summary(self) -> str:
        return f"{self.os_name} | {self.arch} | 内核 {self.kernel} | 包管理 {self.pkg} | init {self.init}"


_DETECT_SCRIPT = r"""
. /etc/os-release 2>/dev/null || true
echo "ID=${ID:-unknown}"
echo "VERSION_ID=${VERSION_ID:-}"
echo "PRETTY_NAME=${PRETTY_NAME:-unknown}"
echo "ARCH=$(uname -m 2>/dev/null || echo unknown)"
echo "KERNEL=$(uname -r 2>/dev/null || echo unknown)"
echo "HOST=$(hostname 2>/dev/null || echo unknown)"
if command -v apt-get >/dev/null 2>&1; then echo "PKG=apt"
elif command -v dnf >/dev/null 2>&1; then echo "PKG=dnf"
elif command -v yum >/dev/null 2>&1; then echo "PKG=yum"
elif command -v zypper >/dev/null 2>&1; then echo "PKG=zypper"
else echo "PKG=unknown"; fi
if command -v systemctl >/dev/null 2>&1 && [ -d /run/systemd/system ]; then echo "INIT=systemd"; else echo "INIT=other"; fi
"""


def _family(distro_id: str, pkg: str) -> str:
    d = distro_id.lower()
    if d in _DEBIAN_IDS:
        return "debian"
    if d in _RHEL_IDS or d in {x.lower() for x in _RHEL_IDS}:
        return "rhel"
    if d in _SUSE_IDS:
        return "suse"
    return {"apt": "debian", "dnf": "rhel", "yum": "rhel", "zypper": "suse"}.get(pkg, "unknown")


def detect_system(ssh: SSHSession) -> SystemInfo:
    res = ssh.run_script(_DETECT_SCRIPT, sudo=False, quiet=True, timeout=60)
    kv: dict[str, str] = {}
    for line in res.out.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()
    pkg = kv.get("PKG", "unknown")
    distro_id = kv.get("ID", "unknown")
    return SystemInfo(
        hostname=kv.get("HOST", "unknown"),
        os_name=kv.get("PRETTY_NAME", "unknown"),
        distro_id=distro_id,
        version_id=kv.get("VERSION_ID", ""),
        family=_family(distro_id, pkg),
        pkg=pkg,
        init=kv.get("INIT", "other"),
        arch=kv.get("ARCH", "unknown"),
        kernel=kv.get("KERNEL", "unknown"),
    )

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


def _fmt_kb(kb: int) -> str:
    """把 KB 数格式化为易读的 GB / MB。"""
    n = max(int(kb or 0), 0)
    if n >= 1024 * 1024:
        return f"{n / 1024 / 1024:.1f} GB"
    if n >= 1024:
        return f"{n / 1024:.1f} MB"
    return f"{n} KB"


def _fmt_uptime(sec: int) -> str:
    """把秒数格式化为「x 天 y 小时 / x 小时 y 分 / x 分」。"""
    n = max(int(sec or 0), 0)
    if n <= 0:
        return "未知"
    days, rem = divmod(n, 86400)
    hours, rem = divmod(rem, 3600)
    mins = rem // 60
    if days > 0:
        return f"{days} 天 {hours} 小时"
    if hours > 0:
        return f"{hours} 小时 {mins} 分"
    return f"{mins} 分"


@dataclass
class ResourceStats:
    """远端资源占用快照（内存 / 磁盘，单位 KB；另含 CPU 负载与运行时长）。"""

    mem_total_kb: int = 0
    mem_available_kb: int = 0
    swap_total_kb: int = 0
    swap_free_kb: int = 0
    disk_total_kb: int = 0
    disk_used_kb: int = 0
    disk_avail_kb: int = 0
    disk_mount: str = "/"
    load1: float = 0.0
    load5: float = 0.0
    load15: float = 0.0
    cpu_cores: int = 0
    uptime_sec: int = 0

    @property
    def mem_used_kb(self) -> int:
        return max(self.mem_total_kb - self.mem_available_kb, 0)

    @property
    def mem_percent(self) -> float:
        if self.mem_total_kb <= 0:
            return 0.0
        return round(self.mem_used_kb * 100.0 / self.mem_total_kb, 1)

    @property
    def swap_used_kb(self) -> int:
        return max(self.swap_total_kb - self.swap_free_kb, 0)

    @property
    def swap_percent(self) -> float:
        if self.swap_total_kb <= 0:
            return 0.0
        return round(self.swap_used_kb * 100.0 / self.swap_total_kb, 1)

    @property
    def disk_percent(self) -> float:
        # df 的 Used/(Used+Avail) 更接近实际占用（不含文件系统保留块）
        base = self.disk_used_kb + self.disk_avail_kb
        if self.disk_avail_kb > 0 and base > 0:
            return round(self.disk_used_kb * 100.0 / base, 1)
        if self.disk_total_kb > 0:
            return round(self.disk_used_kb * 100.0 / self.disk_total_kb, 1)
        return 0.0

    @property
    def load_percent(self) -> float:
        """1 分钟平均负载占全部核心的百分比（每核满载 = 100%）。"""
        if self.cpu_cores <= 0 or self.load1 <= 0:
            return 0.0
        return round(self.load1 * 100.0 / self.cpu_cores, 1)

    def as_dict(self) -> dict:
        return {
            "mem_total_kb": self.mem_total_kb,
            "mem_available_kb": self.mem_available_kb,
            "mem_used_kb": self.mem_used_kb,
            "mem_percent": self.mem_percent,
            "swap_total_kb": self.swap_total_kb,
            "swap_free_kb": self.swap_free_kb,
            "swap_used_kb": self.swap_used_kb,
            "swap_percent": self.swap_percent,
            "disk_total_kb": self.disk_total_kb,
            "disk_used_kb": self.disk_used_kb,
            "disk_avail_kb": self.disk_avail_kb,
            "disk_percent": self.disk_percent,
            "disk_mount": self.disk_mount,
            "load1": self.load1,
            "load5": self.load5,
            "load15": self.load15,
            "cpu_cores": self.cpu_cores,
            "load_percent": self.load_percent,
            "uptime_sec": self.uptime_sec,
        }

    def summary(self) -> str:
        parts = []
        if self.mem_total_kb > 0:
            parts.append(f"内存 {_fmt_kb(self.mem_used_kb)} / {_fmt_kb(self.mem_total_kb)}（{self.mem_percent:.0f}%）")
        if self.disk_total_kb > 0:
            parts.append(
                f"存储 {self.disk_mount} {_fmt_kb(self.disk_used_kb)} / {_fmt_kb(self.disk_total_kb)}（{self.disk_percent:.0f}%）"
            )
        if self.cpu_cores > 0 or self.load1 or self.load5 or self.load15:
            parts.append(
                f"CPU 负载 {self.load1:.2f} / {self.load5:.2f} / {self.load15:.2f}（{self.cpu_cores} 核）"
            )
        if self.uptime_sec > 0:
            parts.append(f"运行 {_fmt_uptime(self.uptime_sec)}")
        return " | ".join(parts) if parts else "资源占用未知"


_RESOURCE_SCRIPT = r"""
awk '
/^MemTotal:/{t=$2}
/^MemAvailable:/{a=$2}
/^MemFree:/{f=$2}
/^Buffers:/{b=$2}
/^Cached:/{c=$2}
/^SwapTotal:/{st=$2}
/^SwapFree:/{sf=$2}
END {
  if (a == 0) a = f + b + c
  printf "MEM_TOTAL=%d\nMEM_AVAIL=%d\nSWAP_TOTAL=%d\nSWAP_FREE=%d\n", t, a, st, sf
}' /proc/meminfo 2>/dev/null
df -Pk / 2>/dev/null | awk 'NR==2 {printf "DISK_TOTAL=%s\nDISK_USED=%s\nDISK_AVAIL=%s\nDISK_MOUNT=%s\n", $2, $3, $4, $6}'
awk 'NR==1 {printf "LOAD1=%s\nLOAD5=%s\nLOAD15=%s\n", $1, $2, $3}' /proc/loadavg 2>/dev/null
awk '/^processor/{n++} END {printf "CPU_CORES=%d\n", n}' /proc/cpuinfo 2>/dev/null
awk 'NR==1 {printf "UPTIME=%.0f\n", $1}' /proc/uptime 2>/dev/null
"""


def parse_resource_stats(text: str) -> ResourceStats:
    kv: dict[str, str] = {}
    for line in text.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            kv[k.strip()] = v.strip()

    def num(key: str) -> int:
        try:
            return max(int(float(kv.get(key, "0") or 0)), 0)
        except (TypeError, ValueError):
            return 0

    def flt(key: str) -> float:
        try:
            return max(float(kv.get(key, "0") or 0), 0.0)
        except (TypeError, ValueError):
            return 0.0

    return ResourceStats(
        mem_total_kb=num("MEM_TOTAL"),
        mem_available_kb=num("MEM_AVAIL"),
        swap_total_kb=num("SWAP_TOTAL"),
        swap_free_kb=num("SWAP_FREE"),
        disk_total_kb=num("DISK_TOTAL"),
        disk_used_kb=num("DISK_USED"),
        disk_avail_kb=num("DISK_AVAIL"),
        disk_mount=kv.get("DISK_MOUNT") or "/",
        load1=flt("LOAD1"),
        load5=flt("LOAD5"),
        load15=flt("LOAD15"),
        cpu_cores=num("CPU_CORES"),
        uptime_sec=num("UPTIME"),
    )


def collect_resources(ssh: SSHSession, timeout: int = 30) -> ResourceStats:
    """读取远端内存与根分区磁盘占用（只读命令，不依赖 sudo）。"""
    res = ssh.run_script(_RESOURCE_SCRIPT, sudo=False, check=False, quiet=True, timeout=timeout)
    return parse_resource_stats(res.out)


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

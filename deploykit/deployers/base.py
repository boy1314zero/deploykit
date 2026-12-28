"""部署器基类、上下文与公共系统操作。"""

from __future__ import annotations

import shlex
from abc import ABC, abstractmethod
from dataclasses import dataclass, field
from typing import Any, Callable, Optional

from ..ssh import SSHError, SSHSession
from ..system import SystemInfo


class DeployError(RuntimeError):
    pass


@dataclass
class DeployContext:
    ssh: SSHSession
    system: SystemInfo
    options: dict[str, Any] = field(default_factory=dict)
    log: Callable[[str], None] = print

    @property
    def mirror(self) -> str:
        return str(self.options.get("mirror", "none"))

    @property
    def use_cn_mirror(self) -> bool:
        return self.mirror == "cn"


class Deployer(ABC):
    """一个可部署环境。新增部署器：继承本类并用 @register_deployer 注册即可。"""

    id: str = ""
    name: str = ""
    description: str = ""
    order: int = 50
    # 该环境对应的 systemd 服务名（按优先级，第一个存在的生效）；无常驻服务的环境留空
    service_units: tuple[str, ...] = ()
    # 可选版本：(值, 显示标签)；留空表示该环境不支持指定版本
    version_options: tuple[tuple[str, str], ...] = ()
    # 默认选中的版本值；空字符串表示“默认/最新”
    default_version: str = ""
    # 默认值为空时，“默认”选项的显示文字
    default_label: str = "默认（最新）"
    # 部署过程中可能创建/修改的系统文件；部署失败回滚时据此删除新建文件或恢复原内容
    managed_files: tuple[str, ...] = ()

    @property
    def version_key(self) -> str:
        return f"{self.id}_version"

    def selected_version(self, ctx: "DeployContext") -> str:
        """读取用户在 CLI/GUI 中选择的版本；未选择返回空字符串。"""
        val = ctx.options.get(self.version_key)
        return str(val).strip() if val is not None else ""

    def is_valid_version(self, value: str) -> bool:
        if not value:
            return True
        return any(value == v for v, _ in self.version_options)

    def version_choices(self) -> list[dict]:
        """给 CLI/GUI 用的下拉选项：默认值不在可选列表中时补一个“默认”项。"""
        choices: list[dict] = []
        values = [v for v, _ in self.version_options]
        if self.default_version not in values:
            choices.append({"value": "", "label": self.default_label})
        for v, label in self.version_options:
            choices.append({"value": v, "label": label})
        return choices

    @abstractmethod
    def detect(self, ctx: DeployContext) -> Optional[str]:
        """返回已安装版本的描述字符串；未安装返回 None。"""

    @abstractmethod
    def deploy(self, ctx: DeployContext) -> None:
        """执行部署。需保证幂等：已安装时跳过或只做收尾配置。"""

    def inspect(self, ctx: DeployContext) -> dict:
        """连接后的环境盘点：是否已安装、版本、服务是否在运行（None 表示无常驻服务/未知）。"""
        try:
            version = self.detect(ctx)
        except Exception:
            version = None
        installed = bool(version)
        unit, running = (None, None)
        if installed and self.service_units:
            unit, running = probe_service(ctx.ssh, self.service_units, ctx.system)
        return {
            "id": self.id,
            "name": self.name,
            "installed": installed,
            "version": version,
            "unit": unit,
            "running": running,
        }


_DEPLOYERS: dict[str, Deployer] = {}


def register_deployer(cls):
    inst = cls()
    if not inst.id:
        raise ValueError(f"{cls.__name__} 缺少 id")
    _DEPLOYERS[inst.id] = inst
    return cls


def get_deployers() -> list[Deployer]:
    return sorted(_DEPLOYERS.values(), key=lambda d: (d.order, d.id))


def get_deployer(deployer_id: str) -> Optional[Deployer]:
    return _DEPLOYERS.get(deployer_id)


def inspect_all(ctx: DeployContext) -> list[dict]:
    """对全部部署器做一次环境盘点（顺序同菜单）。"""
    return [d.inspect(ctx) for d in get_deployers()]


def probe_service(ssh: SSHSession, units: tuple[str, ...], system: SystemInfo) -> tuple[Optional[str], Optional[bool]]:
    """探测服务状态，返回 (unit, running)。running 为 None 表示无法判断（非 systemd 等）。"""
    if not units or system.init != "systemd":
        return None, None
    unit_list = " ".join(shlex.quote(u) for u in units)
    cmd = (
        f"for u in {unit_list}; do "
        'if systemctl list-unit-files "$u.service" 2>/dev/null | grep -q "^$u.service"; then '
        'if systemctl is-active --quiet "$u" 2>/dev/null; then echo "ACTIVE $u"; else echo "INACTIVE $u"; fi; '
        "exit 0; fi; done; echo NONE"
    )
    res = ssh.run(cmd, check=False, quiet=True, timeout=30)
    first = (res.out or "").strip().splitlines()
    if not first:
        return None, None
    line = first[0].strip()
    if line.startswith("ACTIVE "):
        return line.split(" ", 1)[1], True
    if line.startswith("INACTIVE "):
        return line.split(" ", 1)[1], False
    return None, None


# ---------------------------------------------------------------------- 公共操作
def has_command(ssh: SSHSession, name: str) -> bool:
    return ssh.run(f"command -v {shlex.quote(name)} >/dev/null 2>&1", check=False, quiet=True, timeout=30).rc == 0


def cmd_version(ssh: SSHSession, cmd: str) -> Optional[str]:
    res = ssh.run(cmd, check=False, quiet=True, timeout=60)
    lines = [l.strip() for l in (res.out or "").strip().splitlines() if l.strip()]
    return lines[0] if res.ok and lines else None


def os_codename(ctx: DeployContext) -> str:
    """读取发行版代号（如 noble / jammy / bookworm），用于配置官方 APT 源。"""
    res = ctx.ssh.run(
        ". /etc/os-release 2>/dev/null; echo \"${VERSION_CODENAME:-${UBUNTU_CODENAME:-}}\"",
        check=False,
        quiet=True,
        timeout=30,
    )
    lines = [l.strip() for l in (res.out or "").strip().splitlines() if l.strip()]
    return lines[-1] if lines else ""


def pkg_install(ctx: DeployContext, packages: list[str], update: bool = True) -> None:
    pkg = ctx.system.pkg
    pkgs = " ".join(packages)
    s = ctx.ssh
    if pkg == "apt":
        update_line = "apt-get update -qq\n" if update else ""
        script = f"""set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
{update_line}apt-get install -y -qq -o Dpkg::Options::=--force-confdef -o Dpkg::Options::=--force-confold {pkgs}
"""
        s.run_script(script, sudo=True, timeout=1800)
    elif pkg == "dnf":
        s.run_script(f"set -euo pipefail\ndnf install -y -q {pkgs}\n", sudo=True, timeout=1800)
    elif pkg == "yum":
        s.run_script(f"set -euo pipefail\nyum install -y -q {pkgs}\n", sudo=True, timeout=1800)
    elif pkg == "zypper":
        s.run_script(
            f"set -euo pipefail\nzypper --non-interactive --gpg-auto-import-keys install {pkgs}\n",
            sudo=True,
            timeout=1800,
        )
    else:
        raise DeployError(f"无法识别的包管理器: {pkg}")


def enable_service(ctx: DeployContext, unit: str) -> None:
    s = ctx.ssh
    if ctx.system.init == "systemd":
        s.run(f"systemctl enable --now {shlex.quote(unit)}", sudo=True, quiet=True, timeout=120)
    else:
        s.run(f"service {shlex.quote(unit)} start", sudo=True, quiet=True, timeout=120)


def service_active(ssh: SSHSession, unit: str) -> bool:
    res = ssh.run(f"systemctl is-active {shlex.quote(unit)} 2>/dev/null", check=False, quiet=True, timeout=30)
    return res.out.strip() == "active"


def try_install(ctx: DeployContext, packages: list[str], update: bool = True) -> bool:
    try:
        pkg_install(ctx, packages, update=update)
        return True
    except (SSHError, DeployError) as e:
        ctx.log(f"安装 {' '.join(packages)} 失败: {e}")
        return False

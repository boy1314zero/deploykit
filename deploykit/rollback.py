"""部署失败回滚：记录部署前的软件包集合、受管配置文件与服务状态，失败时撤销本次改动。

回滚范围（只撤销“本次部署新增/改动”的内容，不动部署前已有的东西）：
- 软件包：对比部署前后的已安装包集合，只卸载本次新增的包（apt purge / dnf、yum、zypper remove）
- 配置文件：部署器声明的 managed_files，新建的删除，被改写的恢复原内容
- 服务状态：部署前在运行、部署后停掉的服务重新启动；部署前未运行却被启动的服务停止
"""

from __future__ import annotations

import shlex
from dataclasses import dataclass, field

from .deployers.base import DeployContext, probe_service, service_active
from .ssh import SSHCancelled

PKG_QUERY = {
    "apt": "dpkg-query -W -f '${Package}\\n' 2>/dev/null",
    "dnf": "rpm -qa --qf '%{NAME}\\n' 2>/dev/null",
    "yum": "rpm -qa --qf '%{NAME}\\n' 2>/dev/null",
    "zypper": "rpm -qa --qf '%{NAME}\\n' 2>/dev/null",
}


@dataclass
class RollbackSnapshot:
    installed_before: bool = False
    packages_before: set[str] | None = None
    # path -> (existed, content)；existed 为 None 表示无法判断（回滚时跳过）
    files_before: dict[str, tuple[bool | None, str | None]] = field(default_factory=dict)
    service: tuple[str, bool | None] | None = None


@dataclass
class RollbackResult:
    ok: bool
    removed_packages: list[str] = field(default_factory=list)
    restored_files: list[str] = field(default_factory=list)
    message: str = ""

    def as_dict(self) -> dict:
        return {
            "ok": self.ok,
            "removed_packages": self.removed_packages,
            "restored_files": self.restored_files,
            "message": self.message,
        }


def list_packages(ctx: DeployContext) -> set[str] | None:
    """读取当前已安装的软件包名集合；包管理器不支持或命令失败返回 None。"""
    cmd = PKG_QUERY.get(ctx.system.pkg)
    if not cmd:
        return None
    try:
        res = ctx.ssh.run(cmd, check=False, quiet=True, timeout=60)
    except SSHCancelled:
        raise
    except Exception:
        return None
    if res.rc != 0:
        return None
    names = {
        ln.strip()
        for ln in (res.out or "").splitlines()
        if ln.strip() and not ln.startswith(("dpkg-query:", "rpm:"))
    }
    return names or None


def take_snapshot(ctx: DeployContext, deployer) -> RollbackSnapshot:
    """部署前记录状态；读取失败的项会被标记为未知，回滚时不会误删。"""
    snap = RollbackSnapshot()
    try:
        snap.installed_before = bool(deployer.detect(ctx))
    except SSHCancelled:
        raise
    except Exception:
        snap.installed_before = False
    snap.packages_before = list_packages(ctx)
    for path in getattr(deployer, "managed_files", ()) or ():
        try:
            existed = ctx.ssh.exists(path, sudo=True)
            content = ctx.ssh.read_file(path, sudo=True) if existed else None
        except SSHCancelled:
            raise
        except Exception:
            existed, content = None, None
        snap.files_before[path] = (existed, content)
    if deployer.service_units and ctx.system.init == "systemd":
        try:
            unit, running = probe_service(ctx.ssh, deployer.service_units, ctx.system)
        except SSHCancelled:
            raise
        except Exception:
            unit, running = None, None
        if unit:
            snap.service = (unit, running)
    return snap


def _remove_packages(ctx: DeployContext, pkgs: list[str]) -> tuple[bool, str]:
    pkg = ctx.system.pkg
    quoted = " ".join(shlex.quote(p) for p in pkgs)
    if pkg == "apt":
        script = f"set -euo pipefail\nexport DEBIAN_FRONTEND=noninteractive\napt-get purge -y -qq {quoted}\n"
    elif pkg == "dnf":
        script = f"set -euo pipefail\ndnf remove -y -q {quoted}\n"
    elif pkg == "yum":
        script = f"set -euo pipefail\nyum remove -y -q {quoted}\n"
    elif pkg == "zypper":
        script = f"set -euo pipefail\nzypper --non-interactive remove {quoted}\n"
    else:
        return False, f"不支持的包管理器: {pkg}"
    try:
        res = ctx.ssh.run_script(script, sudo=True, check=False, quiet=True, timeout=1800)
    except Exception as e:  # 含 SSHCancelled：回滚被再次取消
        return False, f"卸载软件包失败: {e}"
    if res.rc != 0:
        tail = " / ".join([l for l in (res.out or "").strip().splitlines() if l.strip()][-2:])
        return False, f"卸载软件包失败: {tail or ('rc=' + str(res.rc))}"
    return True, ""


def rollback_deploy(ctx: DeployContext, deployer, snap: RollbackSnapshot, log=None) -> RollbackResult:
    """撤销一次失败部署造成的改动。自身不抛异常，失败原因写进 message。"""
    log = log or ctx.log
    removed: list[str] = []
    restored: list[str] = []
    notes: list[str] = []
    problems: list[str] = []

    # 1) 软件包：只卸载本次新增的
    if snap.packages_before is not None:
        try:
            after = list_packages(ctx)
        except Exception as e:
            after = None
            problems.append(f"读取软件包列表失败: {e}")
        if after is not None:
            added = sorted(after - snap.packages_before)
            if added:
                ok, err = _remove_packages(ctx, added)
                if ok:
                    removed = added
                    shown = "、".join(added[:6]) + (" 等" if len(added) > 6 else "")
                    notes.append(f"已卸载新增软件包 {len(added)} 个（{shown}）")
                else:
                    problems.append(err)

    # 2) 配置文件：新建的删除，被改写的恢复原内容
    for path, (existed, content) in snap.files_before.items():
        if existed is None:
            continue
        try:
            now_exists = ctx.ssh.exists(path, sudo=True)
            if not existed:
                if now_exists:
                    res = ctx.ssh.run(f"rm -f {shlex.quote(path)}", sudo=True, check=False, quiet=True, timeout=30)
                    if res.rc == 0:
                        restored.append(path)
                        notes.append(f"已删除新建文件 {path}")
                    else:
                        problems.append(f"删除 {path} 失败")
            elif content is not None:
                cur = ctx.ssh.read_file(path, sudo=True)
                if cur != content:
                    ctx.ssh.write_file(path, content, mode="0644", sudo=True)
                    restored.append(path)
                    notes.append(f"已恢复文件 {path}")
        except Exception as e:
            problems.append(f"恢复 {path} 失败: {e}")

    # 3) 服务状态
    if snap.service:
        unit, was_running = snap.service
        if was_running is not None:
            try:
                now = service_active(ctx.ssh, unit)
                if was_running and not now:
                    ctx.ssh.run(f"systemctl start {shlex.quote(unit)}", sudo=True, check=False, quiet=True, timeout=120)
                    notes.append(f"已重新启动服务 {unit}")
                elif not was_running and now:
                    ctx.ssh.run(f"systemctl stop {shlex.quote(unit)}", sudo=True, check=False, quiet=True, timeout=120)
                    notes.append(f"已停止服务 {unit}（部署前未运行）")
            except Exception as e:
                problems.append(f"恢复服务 {unit} 状态失败: {e}")

    ok = not problems
    if ok:
        message = "；".join(notes) if notes else "未检测到需要回滚的改动"
    else:
        message = "回滚未完全成功: " + "；".join(problems) + (("；" + "；".join(notes)) if notes else "")
    if log:
        log(f"回滚 {deployer.name if hasattr(deployer, 'name') else deployer}: {message}")
    return RollbackResult(ok=ok, removed_packages=removed, restored_files=restored, message=message)

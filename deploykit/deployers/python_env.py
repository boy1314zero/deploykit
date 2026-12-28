"""Python 3 + pip + venv。"""

from __future__ import annotations

from .base import (
    DeployContext,
    Deployer,
    cmd_version,
    has_command,
    pkg_install,
    register_deployer,
)
from ..ssh import SSHError

PIP_CONF = """[global]
index-url = https://mirrors.aliyun.com/pypi/simple/
trusted-host = mirrors.aliyun.com
"""


@register_deployer
class PythonDeployer(Deployer):
    id = "python"
    name = "Python 3 + pip + venv"
    description = "安装 Python3、pip 与 venv；可选 3.10–3.14（Ubuntu 通过 deadsnakes PPA），国内镜像配置阿里云 PyPI 源"
    order = 40
    version_options = (
        ("3.10", "3.10"),
        ("3.11", "3.11"),
        ("3.12", "3.12"),
        ("3.13", "3.13"),
        ("3.14", "3.14"),
    )
    default_version = ""
    default_label = "系统自带 python3"
    managed_files = ("/etc/pip.conf",)

    def detect(self, ctx: DeployContext):
        return cmd_version(ctx.ssh, "python3 --version")

    def _configure_pip_mirror(self, ctx: DeployContext) -> None:
        if ctx.use_cn_mirror:
            ctx.ssh.write_file("/etc/pip.conf", PIP_CONF, mode="0644", sudo=True)
            ctx.log("pip 全局源已切换为阿里云镜像（/etc/pip.conf）")

    def _deploy_pinned(self, ctx: DeployContext, want: str) -> bool:
        """通过 deadsnakes PPA 安装指定 Python 版本；成功返回 True。"""
        s = ctx.ssh
        binary = f"python{want}"
        if not has_command(s, binary):
            if not (ctx.system.pkg == "apt" and ctx.system.distro_id.lower() == "ubuntu"):
                ctx.log(f"指定 Python 版本（{want}）依赖 Ubuntu 的 deadsnakes PPA，当前系统不支持")
                return False
            if not has_command(s, "add-apt-repository") or not has_command(s, "curl"):
                pkg_install(ctx, ["software-properties-common", "curl", "ca-certificates"])
            script = f"""set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
add-apt-repository -y ppa:deadsnakes/ppa
apt-get update -qq
apt-get install -y -qq python{want} python{want}-venv python{want}-dev
if ! {binary} -m pip --version >/dev/null 2>&1; then
  if ! {binary} -m ensurepip --upgrade >/dev/null 2>&1; then
    tmp="$(mktemp /tmp/deploykit-get-pip.XXXXXX)"
    trap 'rm -f "$tmp"' EXIT
    curl -fsSL https://bootstrap.pypa.io/get-pip.py -o "$tmp"
    {binary} "$tmp"
  fi
fi
"""
            ctx.log(f"正在通过 deadsnakes PPA 安装 Python {want} ...")
            try:
                s.run_script(script, sudo=True, timeout=1800)
            except SSHError as e:
                ctx.log(f"Python {want} 安装失败: {e}")
                return False
            if not has_command(s, binary):
                ctx.log(f"Python {want} 安装后未检测到 {binary} 命令")
                return False
        else:
            ctx.log(f"Python {want} 已安装，跳过安装")

        self._configure_pip_mirror(ctx)
        pip_ver = cmd_version(s, f"{binary} -m pip --version") or "pip unknown"
        ctx.log(f"Python {want} 就绪: {cmd_version(s, f'{binary} --version') or binary}, {pip_ver}")
        return True

    def _deploy_system(self, ctx: DeployContext) -> None:
        s = ctx.ssh
        need: list[str] = []
        if not has_command(s, "python3"):
            need.append("python3")
        if not has_command(s, "pip3") and not has_command(s, "pip"):
            need.append("python3-pip")
        if ctx.system.pkg == "apt":
            if s.run("python3 -c 'import ensurepip' >/dev/null 2>&1", check=False, quiet=True).rc != 0:
                need.append("python3-venv")
        if need:
            pkg_install(ctx, sorted(set(need)))
        else:
            ctx.log("Python3 / pip / venv 已就绪")

        self._configure_pip_mirror(ctx)

        pip_ver = cmd_version(s, "pip3 --version") or cmd_version(s, "pip --version")
        ctx.log(f"Python 就绪: {self.detect(ctx)}, {pip_ver or 'pip unknown'}")

    def deploy(self, ctx: DeployContext) -> None:
        want = self.selected_version(ctx)
        if want:
            if self._deploy_pinned(ctx, want):
                return
            ctx.log(f"无法安装指定版本 Python {want}，回退到系统自带 python3")
        self._deploy_system(ctx)

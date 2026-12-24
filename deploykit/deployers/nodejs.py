"""Node.js LTS + npm。"""

from __future__ import annotations

from .base import (
    DeployContext,
    DeployError,
    Deployer,
    cmd_version,
    has_command,
    pkg_install,
    register_deployer,
)
from ..ssh import SSHError


@register_deployer
class NodeJsDeployer(Deployer):
    id = "nodejs"
    name = "Node.js LTS + npm"
    description = "通过 NodeSource 安装 Node.js（可选 18/20/22/24，默认 24.x），失败时回退系统源"
    order = 30
    version_options = (
        ("18", "18.x"),
        ("20", "20.x"),
        ("22", "22.x"),
        ("24", "24.x"),
    )
    default_version = "24"
    default_label = "24.x"

    def detect(self, ctx: DeployContext):
        return cmd_version(ctx.ssh, "node -v")

    def deploy(self, ctx: DeployContext) -> None:
        s = ctx.ssh
        cur = self.detect(ctx)
        if cur:
            ctx.log(f"已安装 Node.js {cur}，跳过安装")
        else:
            major = self.selected_version(ctx) or str(ctx.options.get("node_major") or "24")
            installed = False
            if ctx.system.pkg in ("apt", "dnf", "yum"):
                base = "https://deb.nodesource.com" if ctx.system.pkg == "apt" else "https://rpm.nodesource.com"
                install_cmd = "apt-get install -y -qq nodejs" if ctx.system.pkg == "apt" else f"{ctx.system.pkg} install -y -q nodejs"
                if not has_command(s, "curl"):
                    pkg_install(ctx, ["curl", "ca-certificates"])
                script = f"""set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
curl -fsSL {base}/setup_{major}.x | bash -
{install_cmd}
"""
                try:
                    ctx.log(f"正在通过 NodeSource 安装 Node.js {major}.x ...")
                    s.run_script(script, sudo=True, timeout=1800)
                    installed = True
                except SSHError as e:
                    ctx.log(f"NodeSource 安装失败，回退到系统源: {e}")
            if not installed:
                if ctx.system.pkg in ("apt", "dnf", "yum", "zypper"):
                    pkg_install(ctx, ["nodejs", "npm"])
                else:
                    raise DeployError("无法识别的包管理器，无法安装 Node.js")
            ver = self.detect(ctx)
            if not ver:
                raise DeployError("Node.js 安装后未检测到 node 命令")
            ctx.log(f"Node.js 安装完成: {ver}")

        if ctx.use_cn_mirror:
            s.run("npm config set registry https://registry.npmmirror.com --global", sudo=True, check=False, quiet=True)
            ctx.log("npm 全局 registry 已切换为 https://registry.npmmirror.com")
        ctx.log(f"npm: {cmd_version(s, 'npm -v') or 'unknown'}")

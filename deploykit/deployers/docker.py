"""Docker Engine + Compose 插件。"""

from __future__ import annotations

import shlex

from .base import (
    DeployContext,
    DeployError,
    Deployer,
    cmd_version,
    enable_service,
    has_command,
    pkg_install,
    register_deployer,
)
from ..ssh import SSHError

DAEMON_JSON = """{
  "log-driver": "json-file",
  "log-opts": {
    "max-size": "50m",
    "max-file": "3"
  }
}
"""


@register_deployer
class DockerDeployer(Deployer):
    id = "docker"
    name = "Docker Engine + Compose 插件"
    description = "官方脚本安装 Docker 引擎与 compose 插件（可选 26/27/28/29），配置日志轮转、开机自启"
    order = 10
    service_units = ("docker",)
    version_options = (
        ("26", "26.x"),
        ("27", "27.x"),
        ("28", "28.x"),
        ("29", "29.x"),
    )
    default_version = ""
    default_label = "最新稳定版（脚本自动选择）"
    managed_files = ("/etc/docker/daemon.json",)

    def detect(self, ctx: DeployContext):
        return cmd_version(ctx.ssh, "docker --version")

    @staticmethod
    def _install_script(version: str, mirror_arg: str) -> str:
        ver_arg = f"--version {shlex.quote(version)} " if version else ""
        return f"""set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
if ! command -v curl >/dev/null 2>&1; then
  {{
    command -v apt-get >/dev/null 2>&1 && (apt-get update -qq && apt-get install -y -qq curl ca-certificates)
  }} || true
fi
tmp="$(mktemp /tmp/deploykit-docker.XXXXXX)"
trap 'rm -f "$tmp"' EXIT
curl -fsSL https://get.docker.com -o "$tmp"
sh "$tmp" {ver_arg}{mirror_arg}
"""

    def deploy(self, ctx: DeployContext) -> None:
        s = ctx.ssh
        ver = self.detect(ctx)
        pinned = self.selected_version(ctx)
        if ver:
            if pinned and pinned not in ver:
                ctx.log(f"已安装: {ver}，跳过安装（指定版本 {pinned}.x 不会覆盖现有安装；如需切换请先卸载）")
            else:
                ctx.log(f"已安装: {ver}，跳过安装")
        else:
            mirror_arg = "--mirror Aliyun" if ctx.use_cn_mirror else ""
            installed = False
            if pinned:
                ctx.log(f"正在通过官方脚本 get.docker.com 安装 Docker Engine {pinned}.x ...")
                try:
                    s.run_script(self._install_script(pinned, mirror_arg), sudo=True, timeout=1800)
                    installed = True
                except SSHError as e:
                    ctx.log(f"指定版本 {pinned}.x 安装失败（{e}），回退到默认最新版本")
                    pinned = ""
            if not installed:
                if not pinned:
                    ctx.log("正在通过官方脚本 get.docker.com 安装 Docker Engine ...")
                try:
                    s.run_script(self._install_script("", mirror_arg), sudo=True, timeout=1800)
                    installed = True
                except SSHError as e:
                    ctx.log(f"官方脚本安装失败，回退到系统软件源: {e}")
            if not installed:
                if ctx.system.pkg == "apt":
                    pkg_install(ctx, ["docker.io"])
                    for cand in ("docker-compose-v2", "docker-compose-plugin"):
                        try:
                            pkg_install(ctx, [cand], update=False)
                            break
                        except SSHError:
                            continue
                elif ctx.system.pkg in ("dnf", "yum"):
                    pkg_install(ctx, ["docker"])
                else:
                    raise DeployError("官方脚本失败且系统包管理器不受支持，无法安装 Docker")

        enable_service(ctx, "docker")

        existing = s.read_file("/etc/docker/daemon.json", sudo=True)
        if existing is None or not existing.strip():
            s.write_file("/etc/docker/daemon.json", DAEMON_JSON, mode="0644", sudo=True)
            if ctx.system.init == "systemd":
                s.run("systemctl restart docker", sudo=True, quiet=True, timeout=120)
            ctx.log("已写入 /etc/docker/daemon.json（json-file 日志轮转 50m x 3）")
        else:
            ctx.log("检测到已有 /etc/docker/daemon.json，保持不变")

        if not s.is_root:
            s.run(f"usermod -aG docker {shlex.quote(s.user)}", sudo=True, check=False, quiet=True)
            ctx.log(f"已将 {s.user} 加入 docker 组（重新登录后免 sudo 使用）")

        if s.run("docker info >/dev/null 2>&1", sudo=True, check=False, quiet=True, timeout=60).rc != 0:
            raise DeployError("Docker 已安装但守护进程未正常运行，请检查 systemctl status docker")

        compose = cmd_version(s, "docker compose version")
        ctx.log(f"Docker 就绪: {self.detect(ctx)}" + (f" / {compose}" if compose else "（未检测到 compose 插件）"))

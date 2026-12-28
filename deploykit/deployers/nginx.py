"""Nginx Web 服务器 / 反向代理。"""

from __future__ import annotations

from .base import (
    DeployContext,
    DeployError,
    Deployer,
    cmd_version,
    enable_service,
    has_command,
    os_codename,
    pkg_install,
    register_deployer,
    try_install,
)
from ..ssh import SSHError

NGINX_KEY_URL = "https://nginx.org/keys/nginx_signing.key"


@register_deployer
class NginxDeployer(Deployer):
    id = "nginx"
    name = "Nginx Web 服务器 / 反向代理"
    description = "安装 Nginx（可选系统源或 nginx.org 官方 stable / mainline），校验配置并设置开机自启"
    order = 20
    service_units = ("nginx",)
    version_options = (
        ("stable", "stable（nginx.org 官方稳定版）"),
        ("mainline", "mainline（nginx.org 官方主线版）"),
    )
    default_version = ""
    default_label = "系统软件源默认版本"
    managed_files = (
        "/etc/apt/sources.list.d/nginx.list",
        "/etc/apt/preferences.d/99nginx",
        "/etc/yum.repos.d/nginx.repo",
        "/usr/share/keyrings/nginx-archive-keyring.gpg",
    )

    def detect(self, ctx: DeployContext):
        return cmd_version(ctx.ssh, "nginx -v 2>&1 || /usr/sbin/nginx -v 2>&1")

    def _install_official(self, ctx: DeployContext, channel: str) -> None:
        s = ctx.ssh
        if ctx.system.pkg == "apt":
            if not has_command(s, "curl") or not has_command(s, "gpg"):
                pkg_install(ctx, ["curl", "ca-certificates", "gnupg"])
            codename = os_codename(ctx)
            if not codename:
                raise DeployError("无法识别发行版代号，无法配置 nginx.org 源")
            os_name = "ubuntu" if ctx.system.distro_id.lower() == "ubuntu" else "debian"
            path = "packages/mainline/" if channel == "mainline" else "packages/"
            base = f"http://nginx.org/{path}{os_name}"
            script = f"""set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
install -d /usr/share/keyrings
curl -fsSL {NGINX_KEY_URL} | gpg --dearmor --yes -o /usr/share/keyrings/nginx-archive-keyring.gpg
cat > /etc/apt/sources.list.d/nginx.list <<'EOF'
deb [signed-by=/usr/share/keyrings/nginx-archive-keyring.gpg] {base} {codename} nginx
EOF
cat > /etc/apt/preferences.d/99nginx <<'EOF'
Package: *
Pin: origin nginx.org
Pin-Priority: 900
EOF
apt-get update -qq
apt-get install -y -qq nginx
"""
        elif ctx.system.pkg in ("dnf", "yum"):
            if not has_command(s, "curl"):
                pkg_install(ctx, ["curl", "ca-certificates"])
            repo_id = "nginx-mainline" if channel == "mainline" else "nginx-stable"
            path = "packages/mainline/centos" if channel == "mainline" else "packages/centos"
            script = f"""set -euo pipefail
cat > /etc/yum.repos.d/nginx.repo <<'EOF'
[{repo_id}]
name=nginx {channel} repo
baseurl=http://nginx.org/{path}/$releasever/$basearch/
gpgcheck=1
enabled=1
gpgkey={NGINX_KEY_URL}
module_hotfixes=true
EOF
{ctx.system.pkg} install -y -q nginx
"""
        else:
            raise DeployError("当前包管理器不支持 nginx.org 官方源")
        s.run_script(script, sudo=True, timeout=1800)

    def _cleanup_official(self, ctx: DeployContext) -> None:
        ctx.ssh.run(
            "rm -f /etc/apt/sources.list.d/nginx.list /etc/apt/preferences.d/99nginx /etc/yum.repos.d/nginx.repo",
            sudo=True,
            check=False,
            quiet=True,
        )

    def deploy(self, ctx: DeployContext) -> None:
        s = ctx.ssh
        cur = self.detect(ctx)
        if cur:
            ctx.log(f"已安装: {cur}，跳过安装")
        else:
            channel = self.selected_version(ctx)
            installed = False
            if channel:
                ctx.log(f"正在通过 nginx.org 官方源安装 Nginx（{channel}）...")
                try:
                    self._install_official(ctx, channel)
                    installed = True
                except (SSHError, DeployError) as e:
                    ctx.log(f"nginx.org {channel} 源安装失败，回退到系统软件源: {e}")
                    self._cleanup_official(ctx)
            if not installed:
                if ctx.system.pkg == "yum" and not has_command(s, "nginx"):
                    try_install(ctx, ["epel-release"])
                pkg_install(ctx, ["nginx"])
        enable_service(ctx, "nginx")
        s.run("nginx -t", sudo=True, quiet=True, timeout=60)
        ctx.log(f"Nginx 就绪并已设置开机自启: {self.detect(ctx)}")
        ctx.log("提示: 若启用防火墙，需要放行 80/443（加固步骤中可填写额外放行端口）")

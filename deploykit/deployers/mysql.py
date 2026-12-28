"""MySQL / MariaDB 数据库服务。"""

from __future__ import annotations

import re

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
)
from ..ssh import SSHError

MYSQL_KEY_URL = "https://repo.mysql.com/RPM-GPG-KEY-mysql-2023"
MYSQL_COMPONENTS = {
    "8.0": "mysql-8.0",
    "8.4": "mysql-8.4-lts",
    "9.7": "mysql-9.7-lts",
}


@register_deployer
class MysqlDeployer(Deployer):
    id = "mysql"
    name = "MySQL / MariaDB 数据库"
    description = "安装数据库服务（可选 MySQL 8.0 / 8.4 LTS / 9.7 LTS，默认发行版自带）并设置开机自启"
    order = 50
    service_units = ("mysql", "mysqld", "mariadb")
    version_options = (
        ("8.0", "8.0（MySQL 官方源）"),
        ("8.4", "8.4 LTS（MySQL 官方源）"),
        ("9.7", "9.7 LTS（MySQL 官方源）"),
    )
    default_version = ""
    default_label = "系统软件源默认（MySQL / MariaDB）"
    managed_files = ("/etc/apt/sources.list.d/mysql.list", "/usr/share/keyrings/mysql.gpg")

    def detect(self, ctx: DeployContext):
        return cmd_version(
            ctx.ssh,
            "mysqld --version 2>/dev/null || /usr/sbin/mysqld --version 2>/dev/null || /usr/sbin/mariadbd --version 2>/dev/null || mysql --version 2>/dev/null",
        )

    def _repo_script(self, ctx: DeployContext, version: str) -> str:
        component = MYSQL_COMPONENTS.get(version)
        if not component:
            raise DeployError(f"不支持的 MySQL 版本: {version}")
        codename = os_codename(ctx)
        if not codename:
            raise DeployError("无法识别发行版代号，无法配置 MySQL 官方源")
        os_name = "ubuntu" if ctx.system.distro_id.lower() == "ubuntu" else "debian"
        return f"""set -euo pipefail
export DEBIAN_FRONTEND=noninteractive
install -d /usr/share/keyrings
curl -fsSL {MYSQL_KEY_URL} | gpg --dearmor --yes -o /usr/share/keyrings/mysql.gpg
cat > /etc/apt/sources.list.d/mysql.list <<'EOF'
deb [signed-by=/usr/share/keyrings/mysql.gpg] https://repo.mysql.com/apt/{os_name} {codename} {component}
EOF
ROOT_PASS="$(head -c 32 /dev/urandom | od -An -tx1 | tr -d ' \\n' | cut -c1-16)"
echo "mysql-community-server mysql-community-server/root-pass password $ROOT_PASS" | debconf-set-selections
echo "mysql-community-server mysql-community-server/re-root-pass password $ROOT_PASS" | debconf-set-selections
apt-get update -qq
apt-get install -y -qq mysql-community-server
echo "DEPLOYKIT_MYSQL_ROOT_PASSWORD=$ROOT_PASS"
"""

    def _install_mysql_repo(self, ctx: DeployContext, version: str) -> None:
        s = ctx.ssh
        if ctx.system.pkg != "apt":
            raise DeployError("指定 MySQL 版本目前仅支持 apt 系（Ubuntu / Debian）")
        if not has_command(s, "curl") or not has_command(s, "gpg"):
            pkg_install(ctx, ["curl", "ca-certificates", "gnupg"])
        res = s.run_script(self._repo_script(ctx, version), sudo=True, timeout=1800)
        m = re.search(r"DEPLOYKIT_MYSQL_ROOT_PASSWORD=([A-Za-z0-9]+)", res.out or "")
        if m:
            ctx.log(f"MySQL root 初始密码: {m.group(1)}（请妥善保存并尽快修改）")

    def _cleanup_mysql_repo(self, ctx: DeployContext) -> None:
        ctx.ssh.run("rm -f /etc/apt/sources.list.d/mysql.list", sudo=True, check=False, quiet=True)

    def deploy(self, ctx: DeployContext) -> None:
        s = ctx.ssh
        cur = self.detect(ctx)
        if cur:
            ctx.log(f"已安装: {cur}")
        else:
            want = self.selected_version(ctx)
            installed = False
            if want:
                if ctx.system.pkg == "apt":
                    ctx.log(f"正在通过 MySQL 官方源安装 MySQL {want} ...")
                    try:
                        self._install_mysql_repo(ctx, want)
                        installed = True
                    except (SSHError, DeployError) as e:
                        ctx.log(f"MySQL {want} 官方源安装失败，回退到系统软件源: {e}")
                        self._cleanup_mysql_repo(ctx)
                else:
                    ctx.log(f"指定 MySQL 版本（{want}）目前仅支持 apt 系，回退到系统软件源")
            if not installed:
                if ctx.system.pkg in ("apt", "dnf", "yum"):
                    try:
                        pkg_install(ctx, ["mysql-server"])
                    except SSHError:
                        ctx.log("mysql-server 不可用，改用 mariadb-server")
                        pkg_install(ctx, ["mariadb-server"])
                elif ctx.system.pkg == "zypper":
                    pkg_install(ctx, ["mariadb"])
                else:
                    raise DeployError("无法识别的包管理器，无法安装数据库")

        unit = None
        for cand in ("mysql", "mysqld", "mariadb"):
            res = s.run(
                f"systemctl list-unit-files {cand}.service 2>/dev/null | grep -q '^{cand}.service'",
                check=False,
                quiet=True,
            )
            if res.rc == 0:
                unit = cand
                break
        unit = unit or "mysql"
        enable_service(ctx, unit)
        ctx.log(f"数据库服务已启动并开机自启（{unit}）")
        ctx.log("提示: 默认仅监听 127.0.0.1/socket；请尽快执行 mysql_secure_installation，并确认 bind-address 未暴露公网")

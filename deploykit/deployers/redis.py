"""Redis 缓存服务。"""

from __future__ import annotations

from .base import (
    DeployContext,
    DeployError,
    Deployer,
    cmd_version,
    enable_service,
    pkg_install,
    register_deployer,
)


@register_deployer
class RedisDeployer(Deployer):
    id = "redis"
    name = "Redis 缓存"
    description = "安装 Redis 并设置开机自启（默认仅监听 127.0.0.1）"
    order = 60
    service_units = ("redis-server", "redis")

    def detect(self, ctx: DeployContext):
        return cmd_version(ctx.ssh, "redis-server --version")

    def deploy(self, ctx: DeployContext) -> None:
        s = ctx.ssh
        cur = self.detect(ctx)
        if cur:
            ctx.log(f"已安装: {cur}")
        else:
            if ctx.system.pkg == "apt":
                pkg_install(ctx, ["redis-server"])
            elif ctx.system.pkg in ("dnf", "yum", "zypper"):
                pkg_install(ctx, ["redis"])
            else:
                raise DeployError("无法识别的包管理器，无法安装 Redis")
        unit = "redis-server" if s.run(
            "systemctl list-unit-files redis-server.service 2>/dev/null | grep -q '^redis-server.service'",
            check=False,
            quiet=True,
        ).rc == 0 else "redis"
        enable_service(ctx, unit)
        ctx.log(f"Redis 就绪并开机自启（{unit}），默认监听 127.0.0.1:6379")

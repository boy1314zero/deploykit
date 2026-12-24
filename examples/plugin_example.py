"""DeployKit 用户插件示例。

把本文件复制到 <项目根>/data/plugins/ 下（文件名不要以下划线开头），
再次运行 `python deploy.py list` 即可看到新增的部署器与复查项。
（旧版本用户插件目录 ~/.deploykit/plugins 在 data 目录不存在时仍会被加载。）

约定：
- 部署器：继承 Deployer，用 @register_deployer 注册；detect() 返回版本字符串或 None，deploy() 需幂等。
  如需让用户选版本：声明 version_options = (("值", "显示名"), ...) 与 default_version，
  在 deploy() 里用 self.selected_version(ctx) 读取选择（CLI 交互/GUI 会自动出现版本选择）。
- 复查项：继承 Auditor，用 @register_auditor 注册；run() 返回 Finding 列表。
- 只依赖 deploykit.deployers.base / deploykit.checks.base 暴露的接口，不要改内置模块。
"""

from __future__ import annotations

from deploykit.checks.base import PASS, WARN, Auditor, Finding, register_auditor
from deploykit.deployers.base import (
    DeployContext,
    Deployer,
    cmd_version,
    pkg_install,
    register_deployer,
)


@register_deployer
class HtopDeployer(Deployer):
    """示例部署器：安装 htop。"""

    id = "htop"
    name = "示例插件: htop 系统监控"
    description = "演示如何新增一个部署器（系统源安装 htop）"
    order = 100

    def detect(self, ctx: DeployContext):
        return cmd_version(ctx.ssh, "htop --version 2>&1")

    def deploy(self, ctx: DeployContext) -> None:
        cur = self.detect(ctx)
        if cur:
            ctx.log(f"已安装: {cur}，跳过")
            return
        pkg_install(ctx, ["htop"])
        ctx.log(f"htop 安装完成: {self.detect(ctx)}")


@register_auditor
class TimeSyncAudit(Auditor):
    """示例复查项：检查系统时间是否已 NTP 同步。"""

    id = "timesync"
    name = "系统时间同步"
    description = "检查 timedatectl 报告的 NTP 同步状态"
    order = 40

    def run(self, ctx: DeployContext) -> list[Finding]:
        res = ctx.ssh.run(
            "timedatectl show -p NTPSynchronized --value 2>/dev/null",
            check=False,
            quiet=True,
            timeout=30,
        )
        val = (res.out or "").strip().lower()
        if val == "yes":
            return [Finding(PASS, "NTP 同步", "系统时间已同步", "", self.id)]
        if val == "no":
            return [
                Finding(
                    WARN,
                    "NTP 同步",
                    "系统时间尚未同步（证书校验、日志时间线可能受影响）",
                    "启用 chrony 或 systemd-timesyncd：systemctl enable --now systemd-timesyncd",
                    self.id,
                )
            ]
        return [Finding(WARN, "NTP 同步", "无法获取 NTP 同步状态（无 systemd-timesyncd / timedatectl）", "", self.id)]

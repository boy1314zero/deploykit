"""基础防护加固：防火墙基线 + 可选的 SSH 加固。

原则：只做低风险、可回退的改动；SSH 加固前必须确认存在可用公钥，避免把自己锁在门外。
"""

from __future__ import annotations

from .deployers.base import (
    DeployContext,
    DeployError,
    enable_service,
    has_command,
    pkg_install,
)
from .ssh import SSHError

SSH_DROPIN_PATH = "/etc/ssh/sshd_config.d/99-deploykit-hardening.conf"


def _ssh_port(ctx: DeployContext) -> int:
    try:
        return int(ctx.options.get("ssh_port") or 22)
    except (TypeError, ValueError):
        return 22


def apply_firewall_baseline(ctx: DeployContext, extra_ports: list[int] | None = None) -> list[str]:
    """启用防火墙：默认拒绝入站，仅放行 SSH 端口与 extra_ports。返回操作说明。"""
    s = ctx.ssh
    port = _ssh_port(ctx)
    extra = [p for p in (extra_ports or []) if p and p != port]
    notes: list[str] = []

    use_ufw = ctx.system.family == "debian" or has_command(s, "ufw")
    if use_ufw:
        if not has_command(s, "ufw"):
            pkg_install(ctx, ["ufw"])
            notes.append("已安装 ufw")
        allow_lines = "\n".join([f"ufw allow {port}/tcp comment 'deploykit ssh'"] + [f"ufw allow {p}/tcp comment 'deploykit app'" for p in extra])
        ctx.log("配置 ufw：默认拒绝入站，放行 SSH" + (f" 与端口 {', '.join(map(str, extra))}" if extra else ""))
        s.run_script(
            f"""set -euo pipefail
{allow_lines}
ufw default deny incoming
ufw default allow outgoing
ufw --force enable
ufw status verbose | head -n 30
""",
            sudo=True,
            timeout=120,
        )
        notes.append(f"ufw 已启用：默认拒绝入站，放行 {port}/tcp" + (f"、{', '.join(f'{p}/tcp' for p in extra)}" if extra else ""))
        return notes

    # 其余发行版走 firewalld
    if not has_command(s, "firewall-cmd"):
        if ctx.system.pkg in ("dnf", "yum", "zypper"):
            pkg_install(ctx, ["firewalld"])
        else:
            raise DeployError("未找到 ufw/firewalld，且系统包管理器不受支持，无法自动配置防火墙")
    enable_service(ctx, "firewalld")
    if port == 22:
        s.run("firewall-cmd --permanent --add-service=ssh", sudo=True, quiet=True, timeout=60)
    else:
        s.run(f"firewall-cmd --permanent --add-port={port}/tcp", sudo=True, quiet=True, timeout=60)
    for p in extra:
        s.run(f"firewall-cmd --permanent --add-port={p}/tcp", sudo=True, quiet=True, timeout=60)
    s.run("firewall-cmd --reload", sudo=True, quiet=True, timeout=60)
    notes.append(f"firewalld 已启用：放行 SSH 端口 {port}" + (f"、{', '.join(f'{p}/tcp' for p in extra)}" if extra else ""))
    ctx.log("；".join(notes))
    return notes


def apply_ssh_hardening(ctx: DeployContext, disable_password_auth: bool = True) -> list[str]:
    """写入 sshd drop-in 配置并校验后重载。

    disable_password_auth=True 时，仅在检测到登录用户或 root 已有 authorized_keys 公钥时才关闭密码登录。
    """
    s = ctx.ssh
    notes: list[str] = []

    # 1) 公钥前提检查
    key_ok = False
    r = s.run("test -s ~/.ssh/authorized_keys && echo yes || echo no", check=False, quiet=True, timeout=30)
    key_ok = r.out.strip().endswith("yes")
    if not key_ok and not s.is_root:
        r2 = s.run("test -s /root/.ssh/authorized_keys && echo yes || echo no", sudo=True, check=False, quiet=True, timeout=30)
        key_ok = r2.out.strip().endswith("yes")

    # 2) 探测 sshd 支持的指令
    support = set()
    res = s.run("(sshd -T 2>/dev/null || /usr/sbin/sshd -T 2>/dev/null) | awk '{print $1}' | sort -u", sudo=True, check=False, quiet=True, timeout=30)
    if res.rc == 0:
        support = {x.strip() for x in res.out.splitlines() if x.strip()}

    lines = [
        "# 由 DeployKit 生成的基础 SSH 加固配置",
        "PermitRootLogin prohibit-password",
        "MaxAuthTries 4",
        "X11Forwarding no",
    ]
    if disable_password_auth and key_ok:
        lines.append("PasswordAuthentication no")
        lines.append("PubkeyAuthentication yes")
        if "kbdinteractiveauthentication" in support:
            lines.append("KbdInteractiveAuthentication no")
        elif "challengeresponseauthentication" in support:
            lines.append("ChallengeResponseAuthentication no")
        notes.append("已关闭密码登录（仅允许密钥）")
    else:
        notes.append("保留密码登录（未检测到可用公钥或用户选择保留）")
        ctx.log("提示: 未检测到登录用户或 root 的 authorized_keys 公钥，为避免锁死，未关闭密码登录")

    # 3) 确保主配置包含 sshd_config.d
    main = s.read_file("/etc/ssh/sshd_config", sudo=True) or ""
    if "sshd_config.d" not in main:
        s.run_script(
            """set -euo pipefail
mkdir -p /etc/ssh/sshd_config.d
cp -a /etc/ssh/sshd_config /etc/ssh/sshd_config.deploykit.bak
grep -q '^[[:space:]]*Include[[:space:]]\\+/etc/ssh/sshd_config.d/' /etc/ssh/sshd_config || sed -i '1i Include /etc/ssh/sshd_config.d/*.conf' /etc/ssh/sshd_config
""",
            sudo=True,
            quiet=True,
        )
        notes.append("已在 /etc/ssh/sshd_config 顶部加入 Include sshd_config.d/*.conf（原文件备份为 sshd_config.deploykit.bak）")

    # 4) 写入 drop-in 并校验
    content = "\n".join(lines) + "\n"
    s.run("mkdir -p /etc/ssh/sshd_config.d", sudo=True, quiet=True, timeout=30)
    old = s.read_file(SSH_DROPIN_PATH, sudo=True)
    s.write_file(SSH_DROPIN_PATH, content, mode="0644", sudo=True)
    test = s.run("sshd -t 2>&1 || /usr/sbin/sshd -t 2>&1", sudo=True, check=False, quiet=True, timeout=30)
    if test.rc != 0:
        # 回滚
        if old is None:
            s.run(f"rm -f {SSH_DROPIN_PATH}", sudo=True, check=False, quiet=True, timeout=30)
        else:
            s.write_file(SSH_DROPIN_PATH, old, mode="0644", sudo=True)
        raise DeployError(f"sshd 配置校验失败，已回滚: {(test.out or '').strip()[:300]}")

    # 5) 重载
    rc = s.run(
        "systemctl reload ssh 2>/dev/null || systemctl reload sshd 2>/dev/null || service ssh reload 2>/dev/null || service sshd reload 2>/dev/null",
        sudo=True,
        check=False,
        quiet=True,
        timeout=60,
    ).rc
    if rc != 0:
        raise DeployError("sshd 配置已写入并通过校验，但重载服务失败，请手工执行 systemctl reload sshd")
    notes.append(f"已写入 {SSH_DROPIN_PATH} 并通过 sshd -t 校验，sshd 已重载")

    eff = s.run(
        "sshd -T 2>/dev/null | grep -E '^(permitrootlogin|passwordauthentication|maxauthtries|pubkeyauthentication) '",
        sudo=True,
        check=False,
        quiet=True,
        timeout=30,
    )
    if eff.rc == 0 and eff.out.strip():
        ctx.log("生效配置: " + "; ".join(eff.out.strip().splitlines()))
    return notes

"""服务器时间同步：以本机当前时间为准校准远端系统时钟。"""

from __future__ import annotations

import time
from dataclasses import asdict, dataclass

from .deployers.base import DeployContext, DeployError
from .ssh import SSHError

_FMT = "%Y-%m-%d %H:%M:%S"

_READ_CMD = "date '+%s|%Z|%Y-%m-%d %H:%M:%S'"

_HWCLOCK_CMD = (
    "if command -v hwclock >/dev/null 2>&1; then "
    "(hwclock --systohc 2>&1 || hwclock -w 2>&1) >/dev/null 2>&1 && echo OK || echo FAIL; "
    "else echo MISSING; fi"
)

# 重启正在运行的时间同步服务，让 NTP 继续接管校时（未运行则不启动新服务）
_NTP_CMD = (
    'for svc in systemd-timesyncd chronyd chrony ntpd ntp; do '
    'if systemctl is-active --quiet "$svc" 2>/dev/null; then '
    'if systemctl restart "$svc" 2>/dev/null; then echo "RESTARTED=$svc"; else echo "RESTART_FAILED=$svc"; fi; '
    "fi; done; echo DONE"
)


@dataclass
class TimeSyncResult:
    target_epoch: int
    before_epoch: int
    after_epoch: int
    drift_before: int  # 服务器 - 本机（正数表示服务器偏快，负数表示偏慢）
    drift_after: int
    timezone: str
    changed: bool
    hwclock: str
    ntp: str

    def as_dict(self) -> dict:
        return asdict(self)

    def summary(self) -> str:
        if not self.changed:
            return f"服务器时间与本机一致（偏差 {self.drift_before:+d} 秒），无需校准"
        return f"服务器时间已同步：偏差 {self.drift_before:+d} 秒 → {self.drift_after:+d} 秒"


def read_remote_clock(ssh) -> tuple[int, str]:
    """读取远端当前 Unix 时间戳与时区缩写。"""
    res = ssh.run(_READ_CMD, check=True, quiet=True, timeout=30)
    lines = [x for x in res.out.strip().splitlines() if x.strip()]
    line = lines[-1] if lines else ""
    parts = line.split("|")
    try:
        epoch = int(parts[0].strip())
    except (ValueError, IndexError):
        raise DeployError(f"无法解析服务器时间: {line[:120]}")
    tz = parts[1].strip() if len(parts) > 1 else ""
    return epoch, tz


def _hwclock_note(tag: str) -> str:
    if tag == "OK":
        return "已写入硬件时钟（hwclock --systohc）"
    if tag == "MISSING":
        return "未找到 hwclock，跳过写入硬件时钟"
    return "硬件时钟写入失败（常见于容器/虚拟化环境，重启后可能恢复旧时间）"


def _ntp_note(out: str) -> str:
    restarted = []
    failed = []
    for line in out.splitlines():
        line = line.strip()
        if line.startswith("RESTARTED="):
            restarted.append(line.split("=", 1)[1])
        elif line.startswith("RESTART_FAILED="):
            failed.append(line.split("=", 1)[1])
    notes = []
    if restarted:
        notes.append("已重启时间同步服务 " + "、".join(restarted) + "，后续由 NTP 继续校时")
    if failed:
        notes.append("时间同步服务重启失败: " + "、".join(failed))
    if not notes:
        notes.append("未检测到运行中的 NTP 服务（本次为手动校时）")
    return "；".join(notes)


def sync_server_time(ctx: DeployContext, now: float | None = None, write_hwclock: bool = True) -> TimeSyncResult:
    """把远端系统时钟校准为本机当前时间；相差 ≤1 秒时不做修改。

    write_hwclock=False 时只校准系统时钟，不写硬件时钟（hwclock）。
    """
    s = ctx.ssh
    mono0 = time.monotonic()
    t0 = time.time() if now is None else float(now)
    target = int(t0)
    utc_txt = time.strftime(_FMT, time.gmtime(target))
    local_txt = time.strftime(_FMT, time.localtime(target))

    before, tz = read_remote_clock(s)
    drift_before = int(round(before - t0))
    ctx.log(f"本机当前时间: {local_txt}（UTC {utc_txt}）")
    ctx.log(
        f"服务器当前时间: {time.strftime(_FMT, time.gmtime(before))} UTC（时区 {tz or '未知'}），"
        f"与本机偏差 {drift_before:+d} 秒"
    )

    if abs(drift_before) <= 1:
        ctx.log("服务器时间与本机相差不超过 1 秒，无需校准")
        return TimeSyncResult(
            target_epoch=target,
            before_epoch=before,
            after_epoch=before,
            drift_before=drift_before,
            drift_after=drift_before,
            timezone=tz,
            changed=False,
            hwclock="",
            ntp="",
        )

    script = f"""set -e
if date -u -s "{utc_txt}" >/dev/null 2>&1; then :; else date -s "@{target}" >/dev/null; fi
date +%s
"""
    try:
        s.run_script(script, sudo=True, quiet=True, timeout=60)
    except SSHError as e:
        raise DeployError(f"设置服务器时间失败（需要 root 或 sudo 权限）: {e}")
    ctx.log(f"已设置服务器系统时间: {utc_txt} UTC")

    if write_hwclock:
        hw = s.run(_HWCLOCK_CMD, sudo=True, check=False, quiet=True, timeout=60)
        hw_tag = ""
        for line in reversed(hw.out.strip().splitlines()):
            if line.strip() in ("OK", "FAIL", "MISSING"):
                hw_tag = line.strip()
                break
        hwclock_note = _hwclock_note(hw_tag)
    else:
        hwclock_note = "未写入硬件时钟（已关闭该选项）"
    ctx.log(f"硬件时钟: {hwclock_note}")

    ntp = s.run(_NTP_CMD, sudo=True, check=False, quiet=True, timeout=120)
    ntp_note = _ntp_note(ntp.out)
    ctx.log(f"NTP: {ntp_note}")

    after, _tz2 = read_remote_clock(s)
    expected = target + (time.monotonic() - mono0)
    drift_after = int(round(after - expected))
    return TimeSyncResult(
        target_epoch=target,
        before_epoch=before,
        after_epoch=after,
        drift_before=drift_before,
        drift_after=drift_after,
        timezone=tz,
        changed=True,
        hwclock=hwclock_note,
        ntp=ntp_note,
    )

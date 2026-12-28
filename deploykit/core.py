"""部署与复查的编排逻辑。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import ui
from .checks import FAIL, INFO, PASS, SEVERITY, WARN, Finding, get_auditors
from .deployers import DeployContext, get_deployer, get_deployers
from .rollback import rollback_deploy, take_snapshot
from .ssh import SSHCancelled

# 通知回调：(level, text)，level ∈ step / ok / warn / err / info
Notify = Callable[[str, str], None]


def _cli_notify(level: str, text: str) -> None:
    fn = {"step": ui.step, "ok": ui.ok, "warn": ui.warn, "err": ui.err, "info": ui.info}.get(level, ui.info)
    fn(text)


@dataclass
class DeployOutcome:
    deployer_id: str
    name: str
    ok: bool
    message: str = ""
    rolled_back: bool = False
    rollback_message: str = ""
    cancelled: bool = False

    def as_dict(self) -> dict:
        return {
            "id": self.deployer_id,
            "name": self.name,
            "ok": self.ok,
            "message": self.message,
            "rolled_back": self.rolled_back,
            "rollback_message": self.rollback_message,
            "cancelled": self.cancelled,
        }


def run_deployers(ctx: DeployContext, ids: list[str], notify: Notify | None = None) -> list[DeployOutcome]:
    """按顺序部署。notify 为 None 时输出到终端；GUI 可传入自己的日志回调。

    每个部署项执行前会记录快照（软件包集合 / 受管配置文件 / 服务状态），失败或被取消时自动回滚；
    可用 ctx.options["rollback"] = False 关闭回滚。取消后不再执行后续部署项。
    """
    notify = notify or _cli_notify
    do_rollback = bool(ctx.options.get("rollback", True))
    outcomes: list[DeployOutcome] = []
    for idx, did in enumerate(ids):
        d = get_deployer(did)
        if d is None:
            notify("err", f"未知部署项: {did}")
            outcomes.append(DeployOutcome(did, did, False, "未知部署项"))
            continue
        notify("step", f"部署: {d.name}")
        snap = None
        if do_rollback:
            try:
                snap = take_snapshot(ctx, d)
            except SSHCancelled:
                outcomes.append(DeployOutcome(d.id, d.name, False, "任务已取消", cancelled=True))
                outcomes.extend(_cancelled_rest(ids[idx + 1 :]))
                break
            except Exception as e:
                notify("warn", f"记录部署前状态失败（本次无法自动回滚）: {e}")

        def _do_rollback() -> tuple[bool, str]:
            if snap is None:
                return False, ""
            notify("info", f"开始回滚 {d.name} 的改动 ...")
            res = rollback_deploy(ctx, d, snap, lambda msg: notify("info", msg))
            notify("ok" if res.ok else "warn", f"回滚结果: {res.message}")
            return res.ok, res.message

        try:
            d.deploy(ctx)
            outcomes.append(DeployOutcome(d.id, d.name, True))
            notify("ok", f"{d.name} 完成")
        except SSHCancelled:
            notify("warn", f"{d.name} 部署被取消")
            rb_ok, rb_msg = _do_rollback()
            outcomes.append(
                DeployOutcome(d.id, d.name, False, "任务已取消", rolled_back=rb_ok, rollback_message=rb_msg, cancelled=True)
            )
            outcomes.extend(_cancelled_rest(ids[idx + 1 :]))
            break
        except Exception as e:
            notify("err", f"{d.name} 部署失败: {e}")
            rb_ok, rb_msg = _do_rollback()
            outcomes.append(DeployOutcome(d.id, d.name, False, str(e), rolled_back=rb_ok, rollback_message=rb_msg))
    return outcomes


def _cancelled_rest(rest: list[str]) -> list[DeployOutcome]:
    out: list[DeployOutcome] = []
    for did in rest:
        d = get_deployer(did)
        out.append(DeployOutcome(did, d.name if d else did, False, "未执行（前序任务已取消）", cancelled=True))
    return out


def run_auditors(ctx: DeployContext, ids: list[str] | None = None) -> list[Finding]:
    findings: list[Finding] = []
    for a in get_auditors():
        if ids and a.id not in ids:
            continue
        try:
            fs = a.run(ctx)
        except Exception as e:
            fs = [Finding(WARN, a.name, f"复查执行出错: {e}", "检查连接与权限后重试", a.id)]
        findings.extend(fs)
    findings.sort(key=lambda f: SEVERITY.get(f.level, 9))
    return findings


def summarize(findings: list[Finding]) -> dict[str, int]:
    counts = {PASS: 0, WARN: 0, FAIL: 0, INFO: 0}
    for f in findings:
        counts[f.level] = counts.get(f.level, 0) + 1
    return counts


def print_findings(findings: list[Finding]) -> None:
    styles = {FAIL: "red", WARN: "yellow", PASS: "green", INFO: "cyan"}
    for f in findings:
        tag = ui.c(f"[{f.level}]", styles.get(f.level, "reset"), "bold")
        print(f"{tag} {ui.c(f.item, 'bold')} — {f.detail}")
        if f.advice:
            print(ui.c(f"       → {f.advice}", "gray"))
    counts = summarize(findings)
    ui.hr()
    print(
        "复查结果: "
        + ui.c(f"{counts[PASS]} 通过", "green")
        + " / "
        + ui.c(f"{counts[WARN]} 警告", "yellow")
        + " / "
        + ui.c(f"{counts[FAIL]} 失败", "red")
        + " / "
        + ui.c(f"{counts[INFO]} 信息", "cyan")
    )


def all_deployer_ids() -> list[str]:
    return [d.id for d in get_deployers()]

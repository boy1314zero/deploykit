"""部署与复查的编排逻辑。"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Callable

from . import ui
from .checks import FAIL, INFO, PASS, SEVERITY, WARN, Finding, get_auditors
from .deployers import DeployContext, get_deployer, get_deployers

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


def run_deployers(ctx: DeployContext, ids: list[str], notify: Notify | None = None) -> list[DeployOutcome]:
    """按顺序部署。notify 为 None 时输出到终端；GUI 可传入自己的日志回调。"""
    notify = notify or _cli_notify
    outcomes: list[DeployOutcome] = []
    for did in ids:
        d = get_deployer(did)
        if d is None:
            notify("err", f"未知部署项: {did}")
            outcomes.append(DeployOutcome(did, did, False, "未知部署项"))
            continue
        notify("step", f"部署: {d.name}")
        try:
            d.deploy(ctx)
            outcomes.append(DeployOutcome(d.id, d.name, True))
            notify("ok", f"{d.name} 完成")
        except Exception as e:
            notify("err", f"{d.name} 部署失败: {e}")
            outcomes.append(DeployOutcome(d.id, d.name, False, str(e)))
    return outcomes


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

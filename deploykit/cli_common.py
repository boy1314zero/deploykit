"""CLI 通用工具与交互式向导。"""

from __future__ import annotations

import getpass
import os
import re

from . import ui
from .checks import FAIL, WARN
from .config import (
    KEYS_DIR,
    PLUGIN_DIR,
    Profile,
    encode_password,
    load_profiles,
    relativize_key_path,
    upsert_profile,
)
from .core import print_findings, run_auditors, summarize
from .deployers import DeployContext, get_deployer, get_deployers, inspect_all
from .hardening import apply_firewall_baseline, apply_ssh_hardening
from .ssh import SSHError, SSHSession
from .system import collect_resources


def _cli():
    """延迟取 cli 门面模块，保证测试 patch("deploykit.cli.*") 生效。"""
    from . import cli

    return cli


# ====================================================================== 工具函数
def _prompt_password(prompt: str) -> str:
    return getpass.getpass(prompt)


def _default_key_path() -> str:
    # 优先项目目录下的 keys/（U 盘携带），其次用户主目录 ~/.ssh
    keys_dir = _cli().KEYS_DIR
    for name in ("id_ed25519", "id_rsa", "id_ecdsa"):
        cand = keys_dir / name
        if cand.is_file():
            return str(cand)
    for cand in ("~/.ssh/id_ed25519", "~/.ssh/id_rsa", "~/.ssh/id_ecdsa"):
        path = os.path.expanduser(cand)
        if os.path.isfile(path):
            return path
    return ""


def _parse_ports(raw: str) -> list[int]:
    ports: list[int] = []
    for tok in re.split(r"[,\s，]+", raw or ""):
        tok = tok.strip()
        if tok.isdigit():
            p = int(tok)
            if 1 <= p <= 65535:
                ports.append(p)
    return sorted(set(ports))


def _parse_versions(raw: str) -> dict[str, str]:
    """解析 --versions "docker=27,nodejs=22,nginx=stable"。"""
    out: dict[str, str] = {}
    for tok in re.split(r"[,\s，]+", raw or ""):
        tok = tok.strip()
        if not tok:
            continue
        if "=" not in tok:
            raise ValueError(f"版本参数格式应为 环境=版本（如 docker=27）: {tok}")
        key, val = tok.split("=", 1)
        key = key.strip().lower()
        val = val.strip()
        if not key:
            raise ValueError(f"版本参数缺少环境 id: {tok}")
        out[key] = val
    return out


def _validate_versions(versions: dict[str, str]) -> str | None:
    """校验版本选择，返回错误信息；全部合法返回 None。"""
    for did, val in versions.items():
        d = get_deployer(did)
        if d is None:
            return f"未知部署项: {did}"
        if not val:
            continue
        if not d.version_options:
            return f"{d.name}（{d.id}）不支持指定版本"
        if not d.is_valid_version(val):
            allowed = " / ".join(v for v, _ in d.version_options)
            return f"{d.id} 不支持的版本 {val}，可选: {allowed}"
    return None


def _ask_versions(ctx: DeployContext, selected: list[str]) -> None:
    """交互式逐项询问所选环境的版本，写入 ctx.options。"""
    for did in selected:
        d = get_deployer(did)
        if d is None or not d.version_options:
            continue
        choices = d.version_choices()
        default_idx = next(
            (i for i, ch in enumerate(choices, 1) if ch["value"] == d.default_version),
            1,
        )
        print()
        print(ui.c(f"{d.name} 版本选择:", "bold"))
        for i, ch in enumerate(choices, 1):
            mark = "  (默认)" if i == default_idx else ""
            print(f"  [{i}] {ch['label']}{mark}")
        raw = ui.ask("请选择版本", str(default_idx))
        val: str | None = None
        if raw.isdigit() and 1 <= int(raw) <= len(choices):
            val = choices[int(raw) - 1]["value"]
        else:
            for ch in choices:
                if raw == ch["value"] or raw == ch["label"]:
                    val = ch["value"]
                    break
        if val is None:
            ui.warn("输入无效，使用默认版本")
            val = d.default_version
        ctx.options[d.version_key] = val
        label = next((ch["label"] for ch in choices if ch["value"] == val), val or d.default_label)
        ui.info(f"{d.id} 版本: {label}")


def _new_profile_wizard() -> Profile | None:
    print()
    host = ui.ask("服务器地址（IP 或域名）")
    if not host:
        ui.err("地址不能为空")
        return None
    port_s = ui.ask("SSH 端口", "22")
    port = int(port_s) if port_s.isdigit() else 22
    user = ui.ask("登录用户名", "root")
    print("认证方式:  [1] 密钥   [2] 密码")
    auth_choice = ui.ask("请选择", "1")
    if auth_choice == "2":
        return Profile(name=f"{user}@{host}", host=host, port=port, user=user, auth="password", key_path="")
    key_path = ui.ask("私钥路径", _default_key_path() or "~/.ssh/id_ed25519")
    return Profile(name=f"{user}@{host}", host=host, port=port, user=user, auth="key", key_path=key_path)


def _choose_profile() -> tuple[Profile, bool] | None:
    """返回 (profile, 是否新建)；用户退出返回 None。"""
    profiles = load_profiles()
    print()
    print(ui.c("选择连接:", "bold"))
    print("  [0] 新建连接")
    items = list(profiles.values())
    for i, p in enumerate(items, 1):
        auth = "密钥" if p.auth == "key" else "密码"
        print(f"  [{i}] {p.name}  ({p.user}@{p.host}:{p.port}, {auth})")
    print("  [q] 退出")
    choice = ui.ask("请选择", "0").lower()
    if choice in ("q", "quit", "exit"):
        return None
    if choice.isdigit() and 1 <= int(choice) <= len(items):
        return items[int(choice) - 1], False
    p = _new_profile_wizard()
    return (p, True) if p else None


def _make_session(profile: Profile, printer: ui.StreamPrinter, password: str | None = None, sudo_password: str | None = None, timeout: int = 15) -> SSHSession:
    pw = password if password is not None else profile.password()
    return SSHSession(
        host=profile.host,
        port=profile.port,
        user=profile.user,
        auth=profile.auth,
        key_path=profile.key_path,
        password=pw,
        sudo_password=sudo_password,
        on_output=printer,
        prompt_password=_prompt_password,
        prompt_passphrase=_prompt_password,
        prompt_sudo=_prompt_password,
        timeout=timeout,
    )


def _print_system(ctx: DeployContext) -> None:
    sysinfo = ctx.system
    ui.ok(f"系统: {sysinfo.summary()}")
    print(f"    主机名: {sysinfo.hostname}  |  发行版 ID: {sysinfo.distro_id} {sysinfo.version_id}")
    try:
        stats = collect_resources(ctx.ssh)
        print(f"    资源: {stats.summary()}")
    except Exception as e:  # 资源读取失败不影响后续流程
        print(f"    资源: 读取失败（{e}）")


def _probe_label(p: dict) -> str:
    """把环境盘点结果转成终端显示文本。"""
    if not p.get("installed"):
        return ui.c("未安装", "gray")
    ver = p.get("version") or ""
    if p.get("running") is True:
        return ui.c(f"已安装 · 运行中  {ver}", "green")
    if p.get("running") is False:
        return ui.c(f"已安装 · 未启动  {ver}", "yellow")
    return ui.c(f"已安装  {ver}", "green")


def _print_inventory(ctx: DeployContext) -> list[dict]:
    """连接后环境盘点：检测服务器上已安装的环境及服务运行状态。"""
    ui.step("环境检测")
    probes = inspect_all(ctx)
    width = max(len(p["id"]) for p in probes) if probes else 8
    for p in probes:
        print(f"  {ui.c(p['id'].ljust(width), 'cyan')}  {p['name']}  {_probe_label(p)}")
    installed = sum(1 for p in probes if p.get("installed"))
    print(ui.c(f"  已安装 {installed}/{len(probes)} 项；已安装的环境在部署时会自动跳过安装，只做必要的收尾配置", "gray"))
    return probes


# ====================================================================== 交互模式
def cmd_interactive() -> int:
    ui.banner()
    picked = _choose_profile()
    if picked is None:
        return 0
    profile, is_new = picked
    printer = ui.StreamPrinter()
    session = _make_session(profile, printer)
    ui.info(f"正在连接 {session.target} ...")
    try:
        session.connect()
    except SSHError as e:
        ui.err(str(e))
        return 1
    ui.ok("SSH 连接成功")

    exit_code = 0
    try:
        system = _cli().detect_system(session)
        ctx = DeployContext(ssh=session, system=system, options={"mirror": "none"}, log=ui.info)
        _print_system(ctx)

        # 新连接：连接成功后保存配置（默认不存密码）
        if is_new:
            if ui.ask_yes_no(f"是否保存该连接配置（名称: {profile.name}）?", True):
                if profile.auth == "password" and session.password and ui.ask_yes_no(
                    "是否一并保存登录密码？注意：仅 base64 混淆存储，并非加密", False
                ):
                    profile.password_enc = encode_password(session.password)
                # 项目目录内的私钥记相对路径，换盘符/换机器仍可用
                profile.key_path = relativize_key_path(profile.key_path)
                upsert_profile(profile)
                ui.ok(f"已保存到 {profile.name}（{PLUGIN_DIR.parent}）")

        # 镜像源
        print()
        if ui.ask_yes_no("是否使用国内镜像源（Docker / NodeSource / pip / npm）?", False):
            ctx.options["mirror"] = "cn"

        # 环境检测 + 部署项菜单
        probes = {p["id"]: p for p in _print_inventory(ctx)}
        deployers = get_deployers()
        ui.step("可部署环境")
        for i, d in enumerate(deployers, 1):
            p = probes.get(d.id)
            status = _probe_label(p) if p else ""
            print(f"  [{i}] {ui.c(d.name, 'bold')}  {ui.c('(' + d.id + ')', 'gray')}  {status}")
            print(f"      {ui.c(d.description, 'gray')}")
        print()
        print("输入编号（逗号分隔，如 1,3），all 全选，直接回车跳过部署")
        selected: list[str] = []
        while True:
            raw = input(ui.c("请选择: ", "bold")).strip().lower()
            if not raw:
                break
            if raw in ("all", "*"):
                selected = [d.id for d in deployers]
                break
            ok = True
            for tok in re.split(r"[,\s，]+", raw):
                if not tok:
                    continue
                if tok.isdigit() and 1 <= int(tok) <= len(deployers):
                    selected.append(deployers[int(tok) - 1].id)
                else:
                    ok = False
                    break
            if ok and selected:
                selected = list(dict.fromkeys(selected))
                break
            selected = []
            ui.warn("输入无效，请输入编号（如 1,3）、all，或直接回车跳过")

        outcomes = []
        if selected:
            _ask_versions(ctx, selected)
            outcomes = _cli().run_deployers(ctx, selected)
            ui.step("部署结果")
            for o in outcomes:
                if o.ok:
                    ui.ok(f"{o.name}")
                else:
                    ui.err(f"{o.name}: {o.message}")
            if any(not o.ok for o in outcomes):
                exit_code = 1

        # 复查
        ui.step("端口防护复查")
        findings = run_auditors(ctx)
        print_findings(findings)

        # 加固
        if any(f.level in (FAIL, WARN) for f in findings):
            print()
            if ui.ask_yes_no("是否应用基础防护加固（防火墙默认拒绝入站，仅放行 SSH 与指定业务端口）?", False):
                extra_default = "80,443" if "nginx" in selected else ""
                raw_ports = ui.ask("额外放行的业务端口（逗号分隔，留空则只放行 SSH）", extra_default)
                try:
                    for note in apply_firewall_baseline(ctx, _parse_ports(raw_ports)):
                        ui.ok(note)
                except Exception as e:
                    ui.err(f"防火墙加固失败: {e}")
                if ui.ask_yes_no("是否同时加固 SSH（禁止 root 密码登录；关闭密码登录需已配置公钥）?", False):
                    try:
                        for note in apply_ssh_hardening(ctx, disable_password_auth=True):
                            ui.ok(note)
                    except Exception as e:
                        ui.err(f"SSH 加固失败: {e}")
                ui.step("加固后复查")
                findings = run_auditors(ctx)
                print_findings(findings)

        counts = summarize(findings)
        ui.step("完成")
        if outcomes:
            ok_n = sum(1 for o in outcomes if o.ok)
            print(f"部署: {ui.c(str(ok_n) + ' 成功', 'green')} / {ui.c(str(len(outcomes) - ok_n) + ' 失败', 'red' if ok_n < len(outcomes) else 'green')}")
        print(f"复查: {counts['PASS']} 通过 / {counts['WARN']} 警告 / {counts['FAIL']} 失败 / {counts['INFO']} 信息")
        if counts[FAIL] > 0:
            exit_code = 1
    finally:
        session.close()
    return exit_code

"""DeployKit 命令行入口：交互式向导 + 非交互子命令。"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import sys

from . import __version__, ui
from .batch import Target, parse_hosts_text
from .checks import FAIL, INFO, PASS, WARN, get_auditors
from .config import (
    KEYS_DIR,
    PLUGIN_DIR,
    Profile,
    delete_profile,
    encode_password,
    load_profiles,
    relativize_key_path,
    upsert_profile,
)
from .containers import (
    ACTION_LABELS,
    container_action,
    container_actions,
    container_logs,
    deploy_container,
    deploy_containers,
    list_containers,
    list_images,
    parse_bulk_specs,
    replace_container,
    upgrade_container,
    upgrade_containers,
    validate_deploy_spec,
    validate_spec_list,
)
from .core import print_findings, run_auditors, run_deployers, summarize
from .deployers import DeployContext, get_deployer, get_deployers, inspect_all
from .hardening import apply_firewall_baseline, apply_ssh_hardening
from .ssh import SSHCancelled, SSHError, SSHSession
from .system import collect_resources, detect_system
from .timesync import sync_server_time


# ====================================================================== 工具函数
def _prompt_password(prompt: str) -> str:
    return getpass.getpass(prompt)


def _default_key_path() -> str:
    # 优先项目目录下的 keys/（U 盘携带），其次用户主目录 ~/.ssh
    for name in ("id_ed25519", "id_rsa", "id_ecdsa"):
        cand = KEYS_DIR / name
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
        system = detect_system(session)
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
            outcomes = run_deployers(ctx, selected)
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


# ====================================================================== 非交互模式
def _add_conn_args(p: argparse.ArgumentParser, with_deploy: bool, audit_opts: bool = True) -> None:
    p.add_argument("-H", "--host", default="", help="服务器地址；多台用逗号分隔（如 1.2.3.4,5.6.7.8）")
    p.add_argument("--hosts-file", default="", help="批量主机清单文件（每行一个：host / host:port / user@host:port，# 开头为注释）")
    p.add_argument("-P", "--port", type=int, default=22)
    p.add_argument("-u", "--user", default="root")
    p.add_argument("--auth", choices=["key", "password"], default="key")
    p.add_argument("-k", "--key", default="", help="私钥路径（默认自动找 ~/.ssh/id_ed25519 或 id_rsa）")
    p.add_argument("--password", default=None, help="登录密码（也可用环境变量 DEPLOYKIT_PASSWORD）")
    p.add_argument("--sudo-password", default=None, help="sudo 密码（也可用环境变量 DEPLOYKIT_SUDO_PASSWORD）")
    if with_deploy:
        p.add_argument("-e", "--env", default="", help="要部署的环境 id，逗号分隔；all 表示全部")
        p.add_argument("--mirror", choices=["none", "cn"], default="none", help="cn 使用国内镜像源")
        p.add_argument(
            "--versions",
            default="",
            help="指定环境版本，逗号分隔，如 docker=27,nodejs=22,nginx=stable,mysql=8.4,python=3.12",
        )
        p.add_argument("--node-major", default=None, help="Node.js 主版本（同 --versions nodejs=22，默认 24）")
        p.add_argument("--no-rollback", action="store_true", help="部署失败时不自动回滚已安装的软件包/配置")
    if audit_opts:
        p.add_argument("--ssh-port", type=int, default=None, help="覆盖 SSH 端口（默认自动探测）")
        p.add_argument("--no-audit", action="store_true", help="不执行复查")
        p.add_argument("--fix", action="store_true", help="复查后自动应用防火墙基线加固")
        p.add_argument("--allow-ports", default="", help="加固时额外放行的业务端口，逗号分隔（如 80,443）")
        p.add_argument("--harden-ssh", action="store_true", help="同时加固 SSH（需配合 --fix）")
    p.add_argument("--quiet", action="store_true", help="不流式输出远端命令日志")
    p.add_argument("--timeout", type=int, default=15, help="SSH 连接超时秒数")
    p.add_argument("--json", action="store_true", help="以 JSON 输出结果（适合脚本集成）")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="deploykit",
        description="服务器快速部署与端口防护复查工具（SSH 密钥/密码登录，插件化部署器与复查项）",
    )
    parser.add_argument("-V", "--version", action="version", version=f"deploykit {__version__}")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("interactive", help="交互式向导（默认）")
    pr = sub.add_parser("run", help="非交互：连接 → 部署 → 复查（可选加固）")
    _add_conn_args(pr, with_deploy=True)
    pa = sub.add_parser("audit", help="非交互：只做端口防护复查")
    _add_conn_args(pa, with_deploy=False)
    pa.add_argument("--node-major", default=None, help=argparse.SUPPRESS)
    pa.add_argument("--versions", default="", help=argparse.SUPPRESS)
    pa.add_argument("-e", "--env", default="", help=argparse.SUPPRESS)
    pa.add_argument("--mirror", choices=["none", "cn"], default="none", help=argparse.SUPPRESS)

    pc = sub.add_parser("containers", aliases=["docker"], help="Docker 容器管理：列表 / 部署 / 升级 / 替换 / 日志 / 启停删除")
    _add_conn_args(pc, with_deploy=False, audit_opts=False)
    pc.add_argument(
        "action",
        choices=["list", "images", "deploy", "upgrade", "replace", "logs", "start", "stop", "restart", "rm"],
        help="操作类型",
    )
    pc.add_argument("name", nargs="?", default="", help="容器名（deploy 时为要创建的容器名；upgrade/replace/logs/启停删除需要）")
    pc.add_argument("--image", default="", help="镜像（deploy 必填；upgrade/replace 指定新镜像）")
    pc.add_argument("--tag", default="", help="新标签（upgrade/replace，配合当前镜像或 --image）")
    pc.add_argument("--ports", default="", help="端口映射，逗号分隔，如 80:80,443:443")
    pc.add_argument("--volumes", default="", help="卷挂载，逗号分隔，如 /data:/data,myvol:/var/lib/data")
    pc.add_argument("--env", action="append", default=[], help="环境变量 KEY=VALUE，可重复使用")
    pc.add_argument("--restart", default="", help="重启策略: no / always / unless-stopped / on-failure[:次数]")
    pc.add_argument("--network", default="", help="容器网络")
    pc.add_argument("--command", dest="container_command", metavar="CMD", default="", help="覆盖镜像 CMD 的启动命令")
    pc.add_argument("--tail", type=int, default=200, help="logs 显示行数（默认 200）")
    pc.add_argument("--force", action="store_true", help="upgrade 时镜像未变化也强制重建")
    pc.add_argument("--spec-file", default="", help="deploy 时从文件批量部署（每行: 容器名|镜像|端口|卷|环境变量|重启策略|网络，或 JSON 数组）")

    sub.add_parser("list", help="列出可用部署器与复查项")
    pt = sub.add_parser("synctime", aliases=["time"], help="以本机当前时间为准校准服务器系统时间（可选写入硬件时钟）")
    _add_conn_args(pt, with_deploy=False, audit_opts=False)
    pt.add_argument("--no-hwclock", action="store_true", help="只校准系统时钟，不写入硬件时钟（hwclock）")
    pp = sub.add_parser("profiles", help="查看或删除已保存的连接")
    pp.add_argument("action", nargs="?", default="list", choices=["list", "rm"])
    pp.add_argument("name", nargs="?")
    return parser


def _session_from_args(args, printer: ui.StreamPrinter, json_mode: bool = False) -> SSHSession | None:
    password = args.password or os.environ.get("DEPLOYKIT_PASSWORD")
    sudo_password = args.sudo_password or os.environ.get("DEPLOYKIT_SUDO_PASSWORD")
    key_path = args.key
    if args.auth == "key" and not key_path:
        key_path = _default_key_path()
    session = SSHSession(
        host=args.host,
        port=args.port,
        user=args.user,
        auth=args.auth,
        key_path=key_path or "",
        password=password,
        sudo_password=sudo_password,
        on_output=printer,
        prompt_password=_prompt_password,
        prompt_passphrase=_prompt_password,
        prompt_sudo=_prompt_password,
        timeout=args.timeout,
    )
    if not json_mode:
        ui.info(f"连接 {session.target} ...")
    try:
        session.connect()
    except SSHError as e:
        ui.err(str(e))
        return None
    if not json_mode:
        ui.ok("连接成功")
    return session


def _collect_targets(args) -> list[Target]:
    """收集本次要操作的主机：-H（可逗号分隔）与 --hosts-file 合并解析。"""
    file_text = ""
    hosts_file = getattr(args, "hosts_file", "") or ""
    if hosts_file:
        try:
            with open(hosts_file, "r", encoding="utf-8-sig") as f:
                file_text = f.read()
        except OSError as e:
            raise ValueError(f"无法读取主机清单文件 {hosts_file}: {e}") from e
    return parse_hosts_text(getattr(args, "host", "") or "", file_text)


def _is_plain_target(args, target: Target) -> bool:
    """是否是 -H 直接给出的单台主机（沿用 _session_from_args 的既有路径）。"""
    return not getattr(args, "hosts_file", "") and target.user == "" and target.port == 0 and target.host == (args.host or "").strip()


def _session_for_target(args, target: Target, printer: ui.StreamPrinter, json_mode: bool = False) -> SSHSession | None:
    password = args.password or os.environ.get("DEPLOYKIT_PASSWORD")
    sudo_password = args.sudo_password or os.environ.get("DEPLOYKIT_SUDO_PASSWORD")
    key_path = args.key
    if args.auth == "key" and not key_path:
        key_path = _default_key_path()
    session = SSHSession(
        host=target.host,
        port=target.port or args.port,
        user=target.user or args.user,
        auth=args.auth,
        key_path=key_path or "",
        password=password,
        sudo_password=sudo_password,
        on_output=printer,
        prompt_password=_prompt_password,
        prompt_passphrase=_prompt_password,
        prompt_sudo=_prompt_password,
        timeout=args.timeout,
    )
    if not json_mode:
        ui.info(f"连接 {session.target} ...")
    try:
        session.connect()
    except SSHError as e:
        ui.err(str(e))
        return None
    if not json_mode:
        ui.ok("连接成功")
    return session


def _print_batch_summary(results: list[dict], title: str = "批量结果") -> None:
    ui.step(title)
    w = max([len(str(r.get("target") or r.get("host") or "")) for r in results] + [8])
    ok_n = sum(1 for r in results if r.get("ok"))
    for r in results:
        status = ui.c("成功", "green") if r.get("ok") else ui.c("失败", "red")
        parts: list[str] = []
        outs = r.get("outcomes") or []
        if outs:
            parts.append(f"部署 {sum(1 for x in outs if x.get('ok'))}/{len(outs)}")
            rb = sum(1 for x in outs if x.get("rolled_back"))
            if rb:
                parts.append(f"已回滚 {rb}")
        c = r.get("counts")
        if c:
            parts.append(f"复查 通过{c.get(PASS, 0)}/警告{c.get(WARN, 0)}/失败{c.get(FAIL, 0)}/信息{c.get(INFO, 0)}")
        if r.get("detail"):
            parts.append(str(r["detail"]))
        if r.get("error"):
            parts.append(str(r["error"]))
        label = str(r.get("target") or r.get("host") or "")
        print(f"  {label.ljust(w)}  {status}  {' | '.join(parts)}")
    print(ui.c(f"共 {len(results)} 台：成功 {ok_n} / 失败 {len(results) - ok_n}", "gray"))


def _run_on_target(args, audit_only: bool, versions: dict[str, str], target: Target, printer: ui.StreamPrinter, multi: bool) -> dict:
    """对单台主机执行 run / audit 流程，返回结果字典（不抛异常，失败记录在 error）。"""
    label = target.label(default_user=args.user, default_port=args.port)
    if multi and not args.json:
        ui.step(f"主机: {label}")
    if _is_plain_target(args, target):
        session = _session_from_args(args, printer, json_mode=args.json)
    else:
        session = _session_for_target(args, target, printer, json_mode=args.json)
    result: dict = {
        "host": target.host,
        "target": label,
        "ok": False,
        "error": None,
        "system": None,
        "counts": None,
        "findings": [],
        "outcomes": [],
    }
    if session is None:
        result["error"] = "连接失败"
        return result
    try:
        system = detect_system(session)
        result["system"] = system.__dict__
        ctx = DeployContext(
            ssh=session,
            system=system,
            options={
                "mirror": args.mirror,
                "node_major": str(args.node_major or "24"),
                "rollback": not getattr(args, "no_rollback", False),
            },
            log=ui.info,
        )
        for did, val in versions.items():
            ctx.options[f"{did}_version"] = val
        if versions.get("nodejs"):
            ctx.options["node_major"] = versions["nodejs"]
        if args.ssh_port:
            ctx.options["ssh_port"] = args.ssh_port
        if not args.json:
            _print_system(ctx)
            if not audit_only:
                _print_inventory(ctx)
                if versions:
                    ui.info("版本选择: " + ", ".join(f"{k}={v or '默认'}" for k, v in versions.items()))

        # 部署
        deploy_failed = False
        if not audit_only and args.env:
            raw = args.env.strip().lower()
            ids = [d.id for d in get_deployers()] if raw == "all" else [x.strip() for x in raw.split(",") if x.strip()]
            outcomes = run_deployers(ctx, ids)
            result["outcomes"] = [o.as_dict() for o in outcomes]
            deploy_failed = any(not o.ok for o in outcomes)
            if not args.json:
                ui.step("部署结果")
                for o in outcomes:
                    (ui.ok if o.ok else ui.err)(f"{o.name}" + ("" if o.ok else f": {o.message}"))
                    if o.rollback_message:
                        ui.info(f"  回滚: {o.rollback_message}")

        # 复查
        findings = []
        if not args.no_audit or audit_only:
            findings = run_auditors(ctx)
            result["findings"] = [f.__dict__ for f in findings]
            if not args.json:
                ui.step("端口防护复查")
                print_findings(findings)

        # 加固
        if args.fix and findings:
            if any(f.level in (FAIL, WARN) for f in findings):
                try:
                    for note in apply_firewall_baseline(ctx, _parse_ports(args.allow_ports)):
                        if not args.json:
                            ui.ok(note)
                except Exception as e:
                    ui.err(f"防火墙加固失败: {e}")
                    deploy_failed = True
            if args.harden_ssh:
                try:
                    for note in apply_ssh_hardening(ctx, disable_password_auth=True):
                        if not args.json:
                            ui.ok(note)
                except Exception as e:
                    ui.err(f"SSH 加固失败: {e}")
                    deploy_failed = True
            findings = run_auditors(ctx)
            result["findings"] = [f.__dict__ for f in findings]
            if not args.json:
                ui.step("加固后复查")
                print_findings(findings)

        counts = summarize(findings) if findings else None
        result["counts"] = counts
        result["ok"] = (not deploy_failed) and (counts is None or counts.get(FAIL, 0) == 0)
        if not result["ok"] and not result["error"]:
            result["error"] = "部署失败" if deploy_failed else f"复查有 {counts.get(FAIL, 0)} 项未通过"
        return result
    except SSHCancelled:
        result["error"] = "已取消"
        return result
    except Exception as e:
        result["error"] = str(e)
        if not args.json:
            ui.err(f"执行失败: {e}")
        return result
    finally:
        session.close()


def _cmd_run(args, audit_only: bool = False) -> int:
    printer = ui.StreamPrinter(enabled=not args.quiet and not args.json)

    # 版本选择：--versions 优先，--node-major 作为 nodejs 的兼容别名
    versions: dict[str, str] = {}
    if getattr(args, "versions", ""):
        try:
            versions = _parse_versions(args.versions)
        except ValueError as e:
            ui.err(str(e))
            return 1
    if getattr(args, "node_major", None):
        versions.setdefault("nodejs", str(args.node_major))
    ver_err = _validate_versions(versions)
    if ver_err:
        ui.err(ver_err)
        return 1

    try:
        targets = _collect_targets(args)
    except ValueError as e:
        ui.err(str(e))
        return 1
    multi = len(targets) > 1
    results: list[dict] = []
    for t in targets:
        results.append(_run_on_target(args, audit_only, versions, t, printer, multi))

    if args.json:
        import json

        payload = results if multi else results[0]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif multi:
        _print_batch_summary(results, "批量执行结果")
    return 0 if all(r["ok"] for r in results) else 1


# ====================================================================== Docker 容器管理
def _print_container_table(items: list[dict]) -> None:
    if not items:
        ui.info("暂无容器")
        return
    w_name = max(4, max(len(c.get("name") or "") for c in items))
    w_state = max(5, max(len(c.get("state") or "") for c in items))
    w_image = max(5, max(len(c.get("image") or "") for c in items))
    print(ui.c(f"{'NAME'.ljust(w_name)}  {'STATE'.ljust(w_state)}  {'IMAGE'.ljust(w_image)}  STATUS / PORTS", "bold"))
    for c in items:
        extra = c.get("status") or ""
        if c.get("ports"):
            extra = f"{extra} | {c['ports']}" if extra else c["ports"]
        print(f"{c.get('name','').ljust(w_name)}  {c.get('state','').ljust(w_state)}  {c.get('image','').ljust(w_image)}  {extra}")


def _print_image_table(items: list[dict]) -> None:
    if not items:
        ui.info("暂无镜像")
        return
    w_repo = max(10, max(len(i.get("repository") or "") for i in items))
    w_tag = max(3, max(len(i.get("tag") or "") for i in items))
    print(ui.c(f"{'REPOSITORY'.ljust(w_repo)}  {'TAG'.ljust(w_tag)}  {'IMAGE ID'.ljust(12)}  SIZE  CREATED", "bold"))
    for i in items:
        print(
            f"{(i.get('repository') or '').ljust(w_repo)}  {(i.get('tag') or '').ljust(w_tag)}  "
            f"{(i.get('id') or '').ljust(12)}  {i.get('size') or ''}  {i.get('created') or ''}"
        )


def _print_container_result(res: dict, action: str, json_mode: bool) -> int:
    """打印批量容器操作结果，返回退出码（有失败项返回 1）。"""
    if json_mode:
        import json

        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0 if not res.get("fail_count") else 1
    for it in res.get("items") or []:
        name = it.get("name", "")
        if it.get("ok"):
            extra = ""
            if it.get("changed") is True:
                r = it.get("result") or {}
                extra = f"（{r.get('old_image')} → {r.get('new_image')}）"
            elif it.get("changed") is False:
                extra = "（镜像已是最新，无需升级）"
            ui.ok(f"容器 {name} {ACTION_LABELS.get(action, action)}成功{extra}")
        else:
            ui.err(f"容器 {name} {ACTION_LABELS.get(action, action)}失败: {it.get('error')}")
    ok_n, fail_n = res.get("ok_count", 0), res.get("fail_count", 0)
    ui.info(f"共 {ok_n + fail_n} 个容器：成功 {ok_n} / 失败 {fail_n}")
    return 0 if not fail_n else 1


def _cmd_containers(args) -> int:
    printer = ui.StreamPrinter(enabled=not args.quiet and not args.json)
    try:
        targets = _collect_targets(args)
    except ValueError as e:
        ui.err(str(e))
        return 1
    multi = len(targets) > 1
    action = args.action
    if multi and action not in ("list", "images"):
        ui.err(f"容器变更操作（{action}）不支持批量主机，请逐台执行；批量仅支持 list / images")
        return 1

    raw_name = (args.name or "").strip()
    names = [x.strip() for x in raw_name.split(",") if x.strip()]

    if not multi:
        t = targets[0]
        if _is_plain_target(args, t):
            session = _session_from_args(args, printer, json_mode=args.json)
        else:
            session = _session_for_target(args, t, printer, json_mode=args.json)
        if session is None:
            return 1
        try:
            system = detect_system(session)
            ctx = DeployContext(ssh=session, system=system, options={}, log=ui.info)
            return _containers_on_ctx(ctx, args, action, raw_name, names)
        except Exception as e:  # DeployError / SSHError / 校验错误统一提示
            if args.json:
                import json

                print(json.dumps({"ok": False, "error": str(e)}, ensure_ascii=False, indent=2))
            else:
                ui.err(str(e))
            return 1
        finally:
            session.close()

    # 批量 list / images：逐台连接
    all_items: list[dict] = []
    for t in targets:
        label = t.label(default_user=args.user, default_port=args.port)
        if not args.json:
            ui.step(f"主机: {label}")
        session = _session_for_target(args, t, printer, json_mode=args.json)
        if session is None:
            all_items.append({"host": t.host, "target": label, "ok": False, "error": "连接失败"})
            continue
        try:
            system = detect_system(session)
            ctx = DeployContext(ssh=session, system=system, options={}, log=ui.info)
            items = list_containers(ctx) if action == "list" else list_images(ctx)
            all_items.append({"host": t.host, "target": label, "ok": True, "items": items})
            if not args.json:
                if action == "list":
                    _print_container_table(items)
                else:
                    _print_image_table(items)
        except Exception as e:
            all_items.append({"host": t.host, "target": label, "ok": False, "error": str(e)})
            if not args.json:
                ui.err(str(e))
        finally:
            session.close()
    if args.json:
        import json

        print(json.dumps(all_items, ensure_ascii=False, indent=2))
    else:
        ok_n = sum(1 for x in all_items if x.get("ok"))
        ui.info(f"共 {len(all_items)} 台：成功 {ok_n} / 失败 {len(all_items) - ok_n}")
    return 0 if all(x.get("ok") for x in all_items) else 1


def _load_spec_file(path: str) -> list[dict]:
    with open(path, "r", encoding="utf-8-sig") as f:
        text = f.read()
    stripped = text.strip()
    if stripped.startswith(("[", "{")):
        import json

        try:
            data = json.loads(stripped)
        except json.JSONDecodeError as e:
            raise ValueError(f"解析 {path} 失败: {e}") from e
        specs = data if isinstance(data, list) else [data]
        return validate_spec_list(specs)
    return parse_bulk_specs(text)


def _containers_on_ctx(ctx: DeployContext, args, action: str, raw_name: str, names: list[str]) -> int:
    if action in ("list", "images"):
        items = list_containers(ctx) if action == "list" else list_images(ctx)
        if args.json:
            import json

            print(json.dumps(items, ensure_ascii=False, indent=2))
        elif action == "list":
            _print_container_table(items)
        else:
            _print_image_table(items)
        return 0

    if action == "deploy":
        if args.spec_file:
            try:
                specs = _load_spec_file(args.spec_file)
            except (OSError, ValueError) as e:
                ui.err(str(e))
                return 1
            res = deploy_containers(ctx, specs)
            return _print_container_result(res, "deploy", args.json)
        spec = validate_deploy_spec(
            {
                "name": raw_name,
                "image": args.image,
                "ports": args.ports,
                "volumes": args.volumes,
                "env": args.env,
                "restart": args.restart or "unless-stopped",
                "network": args.network,
                "command": args.container_command,
            }
        )
        res = deploy_container(ctx, spec)
        if args.json:
            import json

            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if not names:
        ui.err(f"containers {action} 需要指定容器名")
        return 1

    if action == "upgrade":
        if len(names) > 1:
            res = upgrade_containers(ctx, names, image=args.image or None, tag=args.tag or None, force=args.force)
            return _print_container_result(res, "upgrade", args.json)
        res = upgrade_container(ctx, names[0], image=args.image or None, tag=args.tag or None, force=args.force)
        if args.json:
            import json

            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if action == "replace":
        if len(names) > 1:
            ui.err("replace 一次只能替换一个容器（请逐台执行）")
            return 1
        res = replace_container(
            ctx,
            names[0],
            image=args.image or None,
            tag=args.tag or None,
            env=args.env or None,
            ports=args.ports or None,
            volumes=args.volumes or None,
            command=args.container_command or None,
            network=args.network or None,
            restart=args.restart or None,
        )
        if args.json:
            import json

            print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    if action == "logs":
        if len(names) > 1:
            ui.err("logs 一次只能查看一个容器")
            return 1
        text = container_logs(ctx, names[0], args.tail)
        if args.json:
            import json

            print(json.dumps({"name": names[0], "logs": text}, ensure_ascii=False, indent=2))
        else:
            print(text, end="" if text.endswith("\n") or not text else "\n")
        return 0

    if action in ("start", "stop", "restart", "rm"):
        if len(names) > 1:
            res = container_actions(ctx, names, action)
            return _print_container_result(res, action, args.json)
        res = container_action(ctx, names[0], action)
        if args.json:
            import json

            print(json.dumps(res, ensure_ascii=False, indent=2))
        else:
            ui.ok(f"容器 {names[0]} {ACTION_LABELS[action]}成功")
        return 0

    ui.err(f"未知操作: {action}")
    return 1


# ====================================================================== 时间同步
def _cmd_synctime(args) -> int:
    printer = ui.StreamPrinter(enabled=not args.quiet and not args.json)
    try:
        targets = _collect_targets(args)
    except ValueError as e:
        ui.err(str(e))
        return 1
    multi = len(targets) > 1
    results: list[dict] = []
    for t in targets:
        label = t.label(default_user=args.user, default_port=args.port)
        if multi and not args.json:
            ui.step(f"主机: {label}")
        if _is_plain_target(args, t):
            session = _session_from_args(args, printer, json_mode=args.json)
        else:
            session = _session_for_target(args, t, printer, json_mode=args.json)
        item: dict = {"host": t.host, "target": label, "ok": False, "error": None}
        if session is None:
            item["error"] = "连接失败"
            results.append(item)
            continue
        try:
            system = detect_system(session)
            ctx = DeployContext(ssh=session, system=system, options={}, log=ui.info)
            res = sync_server_time(ctx, write_hwclock=not getattr(args, "no_hwclock", False))
            item.update(res.as_dict())
            item["ok"] = True
            item["detail"] = res.summary()
            if not args.json:
                ui.ok(res.summary())
                if res.hwclock:
                    ui.info(f"硬件时钟: {res.hwclock}")
                if res.ntp:
                    ui.info(f"NTP: {res.ntp}")
        except Exception as e:
            item["error"] = str(e)
            if not args.json:
                ui.err(str(e))
        finally:
            session.close()
        results.append(item)
    if args.json:
        import json

        payload = results if multi else results[0]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif multi:
        _print_batch_summary(results, "批量时间同步结果")
    return 0 if all(r.get("ok") for r in results) else 1


# ====================================================================== 其他子命令
def _cmd_list() -> int:
    print(ui.c("可用部署器（deployers）:", "bold"))
    for d in get_deployers():
        print(f"  {ui.c(d.id.ljust(10), 'cyan')} {d.name} — {ui.c(d.description, 'gray')}")
        if d.version_options:
            choices = d.version_choices()
            labels = " / ".join(ch["label"] for ch in choices)
            default_label = next((ch["label"] for ch in choices if ch["value"] == d.default_version), d.default_label)
            print(ui.c(f"  {'':10} 可选版本: {labels}；默认: {default_label}", "gray"))
    print()
    print(ui.c("可用复查项（checks）:", "bold"))
    for a in get_auditors():
        print(f"  {ui.c(a.id.ljust(10), 'cyan')} {a.name} — {ui.c(a.description, 'gray')}")
    print()
    print(ui.c(f"用户插件目录: {PLUGIN_DIR}（放入 *.py 即自动加载）", "gray"))
    return 0


def _cmd_profiles(args) -> int:
    if args.action == "rm":
        if not args.name:
            ui.err("用法: deploykit profiles rm <名称>")
            return 1
        if delete_profile(args.name):
            ui.ok(f"已删除连接: {args.name}")
            return 0
        ui.err(f"未找到连接: {args.name}")
        return 1
    profiles = load_profiles()
    if not profiles:
        ui.info("暂无已保存的连接")
        return 0
    for name, p in profiles.items():
        print(f"  {ui.c(name.ljust(24), 'bold')} {p.user}@{p.host}:{p.port}  认证: {'密钥 ' + p.key_path if p.auth == 'key' else '密码'}"
              + ("  (已存密码)" if p.password_enc else ""))
    return 0


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except Exception:
            pass
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return _dispatch(parser, args)
    except KeyboardInterrupt:
        print()
        ui.warn("已取消（当前远端命令已中断）")
        return 130


def _dispatch(parser: argparse.ArgumentParser, args) -> int:
    if args.command in (None, "interactive"):
        return cmd_interactive()
    if args.command == "list":
        return _cmd_list()
    if args.command == "profiles":
        return _cmd_profiles(args)
    if args.command == "run":
        return _cmd_run(args, audit_only=False)
    if args.command == "audit":
        return _cmd_run(args, audit_only=True)
    if args.command in ("containers", "docker"):
        return _cmd_containers(args)
    if args.command in ("synctime", "time"):
        return _cmd_synctime(args)
    parser.print_help()
    return 0

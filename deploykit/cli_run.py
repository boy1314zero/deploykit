"""CLI 非交互流程：参数解析、连接、run / audit / synctime 及子命令分发。"""

from __future__ import annotations

import argparse
import os
import sys

from . import __version__, ui
from .batch import Target, parse_hosts_text
from .checks import FAIL, INFO, PASS, WARN, get_auditors
from .cli_common import (
    _ask_versions,
    _default_key_path,
    _parse_ports,
    _parse_versions,
    _prompt_password,
    _validate_versions,
    cmd_interactive,
)
from .config import PLUGIN_DIR, delete_profile, load_profiles
from .core import print_findings, run_auditors, summarize
from .deployers import DeployContext, get_deployers
from .hardening import apply_firewall_baseline, apply_ssh_hardening
from .ssh import SSHCancelled, SSHError, SSHSession


def _cli():
    """延迟取 cli 门面模块，保证测试 patch("deploykit.cli.*") 生效。"""
    from . import cli

    return cli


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
        session = _cli()._session_from_args(args, printer, json_mode=args.json)
    else:
        session = _cli()._session_for_target(args, target, printer, json_mode=args.json)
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
        system = _cli().detect_system(session)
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
            outcomes = _cli().run_deployers(ctx, ids)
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
        results.append(_cli()._run_on_target(args, audit_only, versions, t, printer, multi))

    if args.json:
        import json

        payload = results if multi else results[0]
        print(json.dumps(payload, ensure_ascii=False, indent=2))
    elif multi:
        _print_batch_summary(results, "批量执行结果")
    return 0 if all(r["ok"] for r in results) else 1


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
            session = _cli()._session_from_args(args, printer, json_mode=args.json)
        else:
            session = _cli()._session_for_target(args, t, printer, json_mode=args.json)
        item: dict = {"host": t.host, "target": label, "ok": False, "error": None}
        if session is None:
            item["error"] = "连接失败"
            results.append(item)
            continue
        try:
            system = _cli().detect_system(session)
            ctx = DeployContext(ssh=session, system=system, options={}, log=ui.info)
            res = _cli().sync_server_time(ctx, write_hwclock=not getattr(args, "no_hwclock", False))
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
        from .cli_containers import _cmd_containers

        return _cmd_containers(args)
    if args.command in ("synctime", "time"):
        return _cmd_synctime(args)
    parser.print_help()
    return 0

"""CLI Docker 容器管理子命令。"""

from __future__ import annotations

from . import ui
from .cli_run import _collect_targets, _is_plain_target, _print_batch_summary
from .containers import (
    ACTION_LABELS,
    container_action,
    container_logs,
    deploy_container,
    list_containers,
    list_images,
    parse_bulk_specs,
    replace_container,
    upgrade_container,
    validate_deploy_spec,
    validate_spec_list,
)
from .deployers import DeployContext


def _cli():
    """延迟取 cli 门面模块，保证测试 patch("deploykit.cli.*") 生效。"""
    from . import cli

    return cli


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
            session = _cli()._session_from_args(args, printer, json_mode=args.json)
        else:
            session = _cli()._session_for_target(args, t, printer, json_mode=args.json)
        if session is None:
            return 1
        try:
            system = _cli().detect_system(session)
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
        session = _cli()._session_for_target(args, t, printer, json_mode=args.json)
        if session is None:
            all_items.append({"host": t.host, "target": label, "ok": False, "error": "连接失败"})
            continue
        try:
            system = _cli().detect_system(session)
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
            res = _cli().deploy_containers(ctx, specs)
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
            res = _cli().upgrade_containers(ctx, names, image=args.image or None, tag=args.tag or None, force=args.force)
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
            res = _cli().container_actions(ctx, names, action)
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

"""Docker 多容器批量操作：顺序执行，单项失败不影响其余项。"""

from __future__ import annotations

from typing import Any

from .container_spec import ACTIONS, ACTION_LABELS, validate_names, validate_spec_list
from .deployers.base import DeployContext


def _ops():
    """延迟取 containers 门面，保证测试里 patch('deploykit.containers.*') 生效。"""
    from . import containers

    return containers


def deploy_containers(ctx: DeployContext, specs: list[dict]) -> dict:
    """顺序部署多个容器；单项失败不影响其余项，返回逐项结果。"""
    specs = validate_spec_list(specs)
    items: list[dict] = []
    for spec in specs:
        name = spec["name"]
        ctx.log(f"[批量] 部署容器 {name}（镜像 {spec['image']}）...")
        try:
            res = _ops().deploy_container(ctx, spec)
            items.append({"name": name, "ok": True, "result": res})
            ctx.log(f"[批量] 容器 {name} 部署成功")
        except Exception as e:
            items.append({"name": name, "ok": False, "error": str(e)})
            ctx.log(f"[批量] 容器 {name} 部署失败: {e}")
    ok_count = sum(1 for x in items if x["ok"])
    return {"items": items, "ok_count": ok_count, "fail_count": len(items) - ok_count}


def upgrade_containers(
    ctx: DeployContext,
    names: Any,
    *,
    image: str | None = None,
    tag: str | None = None,
    force: bool = False,
) -> dict:
    """顺序升级多个容器（各自拉取当前镜像最新版；失败自动回滚旧容器，不影响其余项）。"""
    name_list = validate_names(names)
    items: list[dict] = []
    for name in name_list:
        ctx.log(f"[批量] 升级容器 {name} ...")
        try:
            res = _ops().upgrade_container(ctx, name, image=image or None, tag=tag or None, force=force)
            items.append({"name": name, "ok": True, "changed": bool(res.get("changed")), "result": res})
            if res.get("changed"):
                ctx.log(f"[批量] 容器 {name} 已升级: {res.get('old_image')} → {res.get('new_image')}")
            else:
                ctx.log(f"[批量] 容器 {name} 镜像已是最新，无需升级")
        except Exception as e:
            items.append({"name": name, "ok": False, "error": str(e)})
            ctx.log(f"[批量] 容器 {name} 升级失败: {e}")
    ok_count = sum(1 for x in items if x["ok"])
    return {"items": items, "ok_count": ok_count, "fail_count": len(items) - ok_count}


def container_actions(ctx: DeployContext, names: Any, action: str) -> dict:
    """对多个容器执行同一操作（start/stop/restart/rm）；单项失败不影响其余项。"""
    action = str(action or "").strip().lower()
    if action not in ACTIONS:
        raise ValueError(f"不支持的容器操作: {action}")
    name_list = validate_names(names)
    label = ACTION_LABELS[action]
    items: list[dict] = []
    for name in name_list:
        try:
            res = _ops().container_action(ctx, name, action)
            items.append({"name": name, "ok": True, "result": res})
            ctx.log(f"[批量] 容器 {name} 已{label}")
        except Exception as e:
            items.append({"name": name, "ok": False, "error": str(e)})
            ctx.log(f"[批量] 容器 {name} {label}失败: {e}")
    ok_count = sum(1 for x in items if x["ok"])
    return {"items": items, "ok_count": ok_count, "fail_count": len(items) - ok_count}

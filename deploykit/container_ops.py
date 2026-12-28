"""Docker 容器操作：查询、部署、升级、替换（安全重建 + 回滚）、启停删除与日志。"""

from __future__ import annotations

import json
import shlex
import time
import uuid
from typing import Any

from .container_config import _run_cmd, _spec_run_args, build_run_args, extract_container_spec
from .container_spec import (
    ACTIONS,
    ACTION_LABELS,
    merge_env,
    normalize_image,
    parse_env_entries,
    parse_ports_spec,
    parse_volumes_spec,
    validate_deploy_spec,
    validate_image,
    validate_name,
    validate_network,
    validate_restart,
)
from .deployers.base import DeployContext, DeployError

# ====================================================================== 基础查询
def _tail(text: str, lines: int = 6) -> str:
    parts = [l for l in (text or "").strip().splitlines() if l.strip()]
    return "\n".join(parts[-lines:])


def _docker(ctx: DeployContext, args: str, *, check: bool = False, quiet: bool = True, timeout: int = 120):
    return ctx.ssh.run(f"docker {args}", sudo=True, check=check, quiet=quiet, timeout=timeout)


def _json_lines(out: str) -> list[dict]:
    rows: list[dict] = []
    for line in (out or "").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(obj, dict):
            rows.append(obj)
    return rows


def list_containers(ctx: DeployContext) -> list[dict]:
    res = _docker(ctx, "ps -a --no-trunc --format '{{json .}}'", timeout=60)
    if res.rc != 0:
        raise DeployError(f"无法获取容器列表（Docker 未安装或未运行？）: {_tail(res.out)}")
    out: list[dict] = []
    for raw in _json_lines(res.out):
        out.append(
            {
                "id": str(raw.get("ID") or ""),
                "name": str(raw.get("Names") or ""),
                "image": str(raw.get("Image") or ""),
                "state": str(raw.get("State") or ""),
                "status": str(raw.get("Status") or ""),
                "ports": str(raw.get("Ports") or ""),
                "created": str(raw.get("RunningFor") or raw.get("CreatedAt") or ""),
                "command": str(raw.get("Command") or ""),
            }
        )
    return out


def list_images(ctx: DeployContext) -> list[dict]:
    res = _docker(ctx, "images --format '{{json .}}'", timeout=60)
    if res.rc != 0:
        raise DeployError(f"无法获取镜像列表: {_tail(res.out)}")
    out: list[dict] = []
    for raw in _json_lines(res.out):
        out.append(
            {
                "repository": str(raw.get("Repository") or ""),
                "tag": str(raw.get("Tag") or ""),
                "id": str(raw.get("ID") or ""),
                "size": str(raw.get("Size") or ""),
                "created": str(raw.get("CreatedSince") or raw.get("CreatedAt") or ""),
            }
        )
    return out


def inspect_container(ctx: DeployContext, name: str) -> dict:
    name = validate_name(name)
    res = _docker(ctx, f"inspect {shlex.quote(name)}", timeout=60)
    if res.rc != 0:
        raise DeployError(f"容器不存在或无法检查: {name}" + (f"（{_tail(res.out, 2)}）" if res.out.strip() else ""))
    try:
        data = json.loads(res.out)
    except json.JSONDecodeError as e:
        raise DeployError(f"解析 docker inspect 输出失败: {e}") from e
    if not isinstance(data, list) or not data or not isinstance(data[0], dict):
        raise DeployError(f"未找到容器: {name}")
    return data[0]


def image_id(ctx: DeployContext, image: str) -> str:
    res = _docker(ctx, f"image inspect -f '{{{{.Id}}}}' {shlex.quote(image)}", timeout=60)
    return res.out.strip() if res.rc == 0 else ""


def pull_image(ctx: DeployContext, image: str) -> str:
    image = validate_image(image)
    ctx.log(f"拉取镜像: {image}")
    res = ctx.ssh.run(f"docker pull {shlex.quote(image)}", sudo=True, check=False, quiet=False, timeout=1800)
    if res.rc != 0:
        raise DeployError(f"拉取镜像失败: {image}\n{_tail(res.out)}")
    return res.out


def container_logs(ctx: DeployContext, name: str, tail: int = 200) -> str:
    name = validate_name(name)
    try:
        n = int(tail)
    except (TypeError, ValueError):
        n = 200
    n = max(1, min(n, 5000))
    res = _docker(ctx, f"logs --tail {n} {shlex.quote(name)} 2>&1", timeout=60)
    if res.rc != 0:
        raise DeployError(f"获取日志失败: {_tail(res.out)}")
    return res.out


def deploy_container(ctx: DeployContext, spec: dict) -> dict:
    """拉取镜像并启动一个新容器；同名容器已存在时报错（不覆盖）。"""
    spec = validate_deploy_spec(spec)
    name = spec["name"]
    check = _docker(
        ctx,
        f"ps -a --filter {shlex.quote('name=^/' + name + '$')} --format '{{{{.Names}}}}'",
        timeout=60,
    )
    if check.rc == 0 and name in [l.strip() for l in check.out.splitlines() if l.strip()]:
        raise DeployError(f"容器已存在: {name}（可用 replace / upgrade 或先删除）")
    pull_image(ctx, spec["image"])
    args = build_run_args(
        name,
        spec["image"],
        env=spec["env"],
        ports=spec["ports"],
        volumes=spec["volumes"],
        restart=spec["restart"],
        network=spec["network"],
        command=spec["command"],
    )
    ctx.log(f"启动容器 {name}（镜像 {spec['image']}）...")
    res = ctx.ssh.run(_run_cmd(args), sudo=True, check=False, quiet=True, timeout=600)
    if res.rc != 0:
        raise DeployError(f"创建容器失败: {_tail(res.out)}")
    lines = [l.strip() for l in res.out.splitlines() if l.strip()]
    cid = lines[-1][:12] if lines else ""
    ctx.log(f"容器已启动: {name}" + (f"（id={cid}）" if cid else ""))
    return {
        "name": name,
        "image": spec["image"],
        "id": cid,
        "ports": spec["ports"],
        "volumes": spec["volumes"],
        "restart": spec["restart"],
        "network": spec["network"],
    }


def _recreate(ctx: DeployContext, name: str, cfg: dict, new_image: str, spec: dict) -> str:
    """安全重建容器：失败自动回滚到旧容器。返回新容器镜像 ID。"""
    old_running = bool((cfg.get("State") or {}).get("Running"))
    backup = f"{name[:80]}-dk-old-{time.strftime('%Y%m%d%H%M%S')}-{uuid.uuid4().hex[:4]}"
    args = _spec_run_args(name, new_image, spec)

    def rollback() -> None:
        ctx.log(f"回滚: 恢复原容器 {name}")
        _docker(ctx, f"rm -f {shlex.quote(name)}", timeout=120)
        _docker(ctx, f"rename {shlex.quote(backup)} {shlex.quote(name)}", timeout=60)
        if old_running:
            _docker(ctx, f"start {shlex.quote(name)}", timeout=120)

    if old_running:
        ctx.log(f"停止旧容器 {name} ...")
        res = _docker(ctx, f"stop {shlex.quote(name)}", timeout=120)
        if res.rc != 0:
            raise DeployError(f"停止旧容器失败: {_tail(res.out)}")
    res = _docker(ctx, f"rename {shlex.quote(name)} {shlex.quote(backup)}", timeout=60)
    if res.rc != 0:
        if old_running:
            _docker(ctx, f"start {shlex.quote(name)}", timeout=120)
        raise DeployError(f"备份旧容器失败: {_tail(res.out)}")

    ctx.log(f"创建新容器 {name}（镜像 {new_image}）...")
    run_res = ctx.ssh.run(_run_cmd(args), sudo=True, check=False, quiet=True, timeout=600)
    if run_res.rc != 0:
        rollback()
        raise DeployError(f"创建新容器失败，已回滚原容器: {_tail(run_res.out)}")

    if old_running:
        st = _docker(ctx, f"inspect -f '{{{{.State.Running}}}}' {shlex.quote(name)}", timeout=60)
        if st.out.strip().lower() != "true":
            log_res = _docker(ctx, f"logs --tail 20 {shlex.quote(name)} 2>&1", timeout=60)
            rollback()
            tail = _tail(log_res.out, 4)
            raise DeployError("新容器启动后未保持运行，已回滚原容器" + (f": {tail}" if tail else ""))

    for net in spec.get("extra_networks") or []:
        _docker(ctx, f"network connect {shlex.quote(net)} {shlex.quote(name)}", timeout=60)

    _docker(ctx, f"rm -f {shlex.quote(backup)}", timeout=120)
    new_id = _docker(ctx, f"inspect -f '{{{{.Image}}}}' {shlex.quote(name)}", timeout=60).out.strip()
    return new_id


def upgrade_container(
    ctx: DeployContext,
    name: str,
    *,
    image: str | None = None,
    tag: str | None = None,
    force: bool = False,
) -> dict:
    """升级容器：拉取镜像（可换镜像/标签），若镜像变化则保留配置重建容器。"""
    name = validate_name(name)
    cfg = inspect_container(ctx, name)
    old_image = str((cfg.get("Config") or {}).get("Image") or "")
    new_image = (image or old_image).strip()
    if tag:
        new_image = normalize_image(new_image, tag)
    new_image = validate_image(new_image)
    old_id = str(cfg.get("Image") or "")
    pull_image(ctx, new_image)
    new_id = image_id(ctx, new_image)
    if not force and new_image == old_image and new_id and old_id and new_id == old_id:
        ctx.log(f"镜像未变化（{new_id[:12]}），容器 {name} 无需升级")
        return {
            "changed": False,
            "name": name,
            "old_image": old_image,
            "new_image": new_image,
            "old_id": old_id,
            "new_id": new_id,
        }
    ctx.log(f"镜像已更新: {old_id[:12] or '?'} → {new_id[:12] or '?'}，重建容器 {name} ...")
    spec = extract_container_spec(cfg)
    result_id = _recreate(ctx, name, cfg, new_image, spec)
    ctx.log(f"容器 {name} 升级完成: {new_image}")
    return {
        "changed": True,
        "name": name,
        "old_image": old_image,
        "new_image": new_image,
        "old_id": old_id,
        "new_id": new_id or result_id,
    }


def replace_container(
    ctx: DeployContext,
    name: str,
    *,
    image: str | None = None,
    tag: str | None = None,
    env: Any = None,
    ports: Any = None,
    volumes: Any = None,
    command: Any = None,
    network: str | None = None,
    restart: str | None = None,
) -> dict:
    """替换容器：以现有配置为基础，按需换镜像/追加环境变量/替换端口、卷、命令等并安全重建。"""
    name = validate_name(name)
    cfg = inspect_container(ctx, name)
    spec = extract_container_spec(cfg)
    old_image = spec["image"]
    new_image = (image or old_image).strip()
    if tag:
        new_image = normalize_image(new_image, tag)
    new_image = validate_image(new_image)
    if env:
        spec["env"] = merge_env(spec["env"], parse_env_entries(env))
    if ports:
        spec["ports"] = parse_ports_spec(ports)
    if volumes:
        spec["volumes"] = parse_volumes_spec(volumes)
    if command:
        spec["command"] = shlex.split(command) if isinstance(command, str) else [str(x) for x in command]
    if network:
        spec["network"] = validate_network(network)
    if restart:
        spec["restart"] = validate_restart(restart)
    if new_image != old_image:
        pull_image(ctx, new_image)
    ctx.log(f"替换容器 {name}: {old_image} → {new_image} ...")
    new_id = _recreate(ctx, name, cfg, new_image, spec)
    ctx.log(f"容器 {name} 替换完成")
    return {"name": name, "old_image": old_image, "new_image": new_image, "new_id": new_id}


def container_action(ctx: DeployContext, name: str, action: str) -> dict:
    name = validate_name(name)
    action = str(action or "").strip().lower()
    if action not in ACTIONS:
        raise ValueError(f"不支持的容器操作: {action}")
    if action == "rm":
        cmd = f"rm -f {shlex.quote(name)}"
    else:
        cmd = f"{action} {shlex.quote(name)}"
    res = _docker(ctx, cmd, timeout=180)
    if res.rc != 0:
        raise DeployError(f"容器{ACTION_LABELS[action]}失败: {_tail(res.out)}")
    return {"name": name, "action": action}

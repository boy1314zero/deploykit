"""Docker 容器管理：列表、部署、升级、替换、日志与启停删除。

设计要点：
- 所有 docker 命令都经 SSH 以 sudo 执行（root 用户直接执行），参数全部 shlex.quote。
- 升级 / 替换采用安全重建：停止旧容器 → 改名备份 → 用原配置创建新容器 → 校验运行 → 删除备份；
  任一步失败自动删除新容器、恢复旧容器并重新启动（若原本在运行）。
- 从 `docker inspect` 还原端口、挂载卷、环境变量、重启策略、网络、标签、命令、特权/能力等配置。
"""

from __future__ import annotations

import json
import re
import shlex
import time
import uuid
from typing import Any

from .deployers.base import DeployContext, DeployError

NAME_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_.-]{0,127}$")
IMAGE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/:@-]{0,254}$")
TAG_RE = re.compile(r"^[A-Za-z0-9_][A-Za-z0-9_.-]{0,127}$")
ENV_RE = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=(.*)$", re.S)
NETWORK_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.:-]{0,127}$")
RESTART_RE = re.compile(r"^(no|always|unless-stopped|on-failure(:\d+)?)$")
VOLUME_MODES = {"ro", "rw", "z", "Z", "delegated", "cached", "consistent", "nocopy"}
ACTIONS = ("start", "stop", "restart", "rm")
ACTION_LABELS = {"start": "启动", "stop": "停止", "restart": "重启", "rm": "删除"}


# ====================================================================== 输入校验
def validate_name(name: Any) -> str:
    value = str(name or "").strip()
    if not value:
        raise ValueError("容器名不能为空")
    if not NAME_RE.match(value):
        raise ValueError("容器名只能包含字母、数字、下划线、点和短横线，且以字母或数字开头")
    return value


def validate_image(image: Any) -> str:
    value = str(image or "").strip()
    if not value:
        raise ValueError("镜像不能为空")
    if not IMAGE_RE.match(value) or ".." in value:
        raise ValueError(f"镜像格式不合法: {value}（示例: nginx:1.27 或 registry.example.com/app:2.1）")
    return value


def validate_tag(tag: Any) -> str:
    value = str(tag or "").strip()
    if not value:
        return ""
    if not TAG_RE.match(value):
        raise ValueError(f"镜像标签不合法: {value}")
    return value


def validate_network(network: Any) -> str:
    value = str(network or "").strip()
    if not value:
        return ""
    if not NETWORK_RE.match(value):
        raise ValueError(f"网络名不合法: {value}")
    return value


def validate_restart(policy: Any) -> str:
    value = str(policy or "").strip() or "no"
    if not RESTART_RE.match(value):
        raise ValueError(f"重启策略不合法: {value}（可选 no / always / unless-stopped / on-failure[:次数]）")
    return value


def normalize_image(image: str, tag: str = "") -> str:
    """把镜像引用换成指定标签；正确保留 registry 端口（registry:5000/app）。"""
    image = validate_image(image)
    tag = validate_tag(tag)
    if not tag:
        return image
    if "@" in image:
        raise ValueError("指定 --tag 时镜像不能带 @digest")
    last_slash = image.rfind("/")
    colon = image.rfind(":")
    base = image[:colon] if colon > last_slash else image
    return f"{base}:{tag}"


def _tokens(value: Any, *, commas: bool = True) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (list, tuple)):
        return [str(x).strip() for x in value if str(x).strip()]
    text = str(value)
    parts = re.split(r"[,\s]+", text) if commas else text.splitlines()
    return [p.strip() for p in parts if p.strip()]


def parse_ports_spec(value: Any) -> list[str]:
    """解析端口映射列表，如 "80:80, 127.0.0.1:8080:80, 53:53/udp"。"""
    out: list[str] = []
    for spec in _tokens(value):
        proto = ""
        base = spec
        if "/" in spec:
            base, proto = spec.rsplit("/", 1)
            if proto not in ("tcp", "udp"):
                raise ValueError(f"端口协议只支持 tcp/udp: {spec}")
        parts = base.split(":")
        if len(parts) == 1:
            hport, cport = "", parts[0]
        elif len(parts) == 2:
            hport, cport = parts
        elif len(parts) == 3:
            ip, hport, cport = parts
            if not re.match(r"^\d{1,3}(\.\d{1,3}){3}$", ip):
                raise ValueError(f"端口绑定 IP 不合法: {spec}")
            if any(int(x) > 255 for x in ip.split(".")):
                raise ValueError(f"端口绑定 IP 不合法: {spec}")
        else:
            raise ValueError(f"端口映射格式不合法: {spec}（示例: 80:80 或 127.0.0.1:8080:80）")
        for label, p in (("主机端口", hport), ("容器端口", cport)):
            if p == "" and label == "主机端口":
                continue
            if not p.isdigit() or not (1 <= int(p) <= 65535):
                raise ValueError(f"{label}不合法: {spec}")
        out.append(spec)
    return out


def parse_volumes_spec(value: Any) -> list[str]:
    """解析卷挂载列表，如 "/data/html:/usr/share/nginx/html:ro, redis-data:/data"。"""
    out: list[str] = []
    for spec in _tokens(value):
        parts = spec.split(":")
        if len(parts) not in (2, 3) or not parts[0].strip() or not parts[1].strip():
            raise ValueError(f"卷挂载格式不合法: {spec}（示例: /data:/app 或 myvol:/data:ro）")
        if any(any(ch.isspace() for ch in p) for p in parts):
            raise ValueError(f"卷挂载不能包含空白字符: {spec}")
        if len(parts) == 3:
            modes = parts[2].split(",")
            if not modes or any(m not in VOLUME_MODES for m in modes):
                raise ValueError(f"卷挂载选项不合法: {spec}（可选 ro / rw / z / Z 等）")
        out.append(spec)
    return out


def parse_env_entries(value: Any) -> list[str]:
    """解析环境变量，支持列表或按行分隔的字符串。"""
    out: list[str] = []
    for item in _tokens(value, commas=False):
        if not ENV_RE.match(item):
            raise ValueError(f"环境变量格式不合法: {item}（应为 KEY=VALUE）")
        out.append(item)
    return out


def merge_env(base: list[str], extra: list[str]) -> list[str]:
    """合并环境变量：同 KEY 覆盖，新 KEY 追加，保持原顺序。"""
    result = list(base or [])
    index: dict[str, int] = {}
    for i, item in enumerate(result):
        if "=" in item:
            index[item.split("=", 1)[0]] = i
    for item in extra or []:
        key = item.split("=", 1)[0]
        if key in index:
            result[index[key]] = item
        else:
            index[key] = len(result)
            result.append(item)
    return result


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


# ====================================================================== 配置还原与命令构造
def _restart_from_cfg(cfg: dict) -> str:
    rp = (cfg.get("HostConfig") or {}).get("RestartPolicy") or {}
    name = rp.get("Name") or "no"
    if name == "on-failure" and rp.get("MaximumRetryCount"):
        return f"on-failure:{rp['MaximumRetryCount']}"
    return name


def _ports_from_cfg(cfg: dict) -> list[str]:
    ports: list[str] = []
    bindings = (cfg.get("HostConfig") or {}).get("PortBindings") or {}
    for cport, binds in bindings.items():
        for b in binds or []:
            hip = str((b or {}).get("HostIp") or "")
            hport = str((b or {}).get("HostPort") or "")
            if hport:
                ports.append(f"{hip + ':' if hip else ''}{hport}:{cport}")
            else:
                ports.append(str(cport))
    return ports


def _volumes_from_cfg(cfg: dict) -> tuple[list[str], list[str]]:
    """返回 (volumes, tmpfs)。优先用 Mounts（同时覆盖 bind 与命名卷），否则回退 HostConfig.Binds。"""
    volumes: list[str] = []
    tmpfs: list[str] = []
    mounts = cfg.get("Mounts") or []
    if mounts:
        for m in mounts:
            mtype = m.get("Type")
            dest = str(m.get("Destination") or "")
            if not dest:
                continue
            if mtype == "tmpfs":
                tmpfs.append(dest)
                continue
            src = str(m.get("Name") or m.get("Source") or "") if mtype == "volume" else str(m.get("Source") or "")
            if not src:
                continue
            suffix = "" if m.get("RW", True) else ":ro"
            volumes.append(f"{src}:{dest}{suffix}")
        return volumes, tmpfs
    for b in (cfg.get("HostConfig") or {}).get("Binds") or []:
        volumes.append(str(b))
    return volumes, tmpfs


def _devices_from_cfg(cfg: dict) -> list[str]:
    out: list[str] = []
    for d in (cfg.get("HostConfig") or {}).get("Devices") or []:
        host = str(d.get("PathOnHost") or "")
        cont = str(d.get("PathInContainer") or "")
        perm = str(d.get("CgroupPermissions") or "")
        if not host and not cont:
            continue
        spec = f"{host}:{cont}" if cont else host
        if perm and perm != "rwm":
            spec += f":{perm}"
        out.append(spec)
    return out


def extract_container_spec(cfg: dict) -> dict:
    """从 docker inspect 结果提取重建容器所需的配置。"""
    config = cfg.get("Config") or {}
    host = cfg.get("HostConfig") or {}
    volumes, tmpfs = _volumes_from_cfg(cfg)
    cmd = config.get("Cmd")
    if isinstance(cmd, str):
        cmd = shlex.split(cmd)
    elif not isinstance(cmd, list):
        cmd = []
    network = str(host.get("NetworkMode") or "")
    if network == "default":
        network = ""
    mode = network
    extra_networks = [
        n
        for n in ((cfg.get("NetworkSettings") or {}).get("Networks") or {}).keys()
        if n not in (mode, "bridge", "host", "none")
    ]
    labels = config.get("Labels") or {}
    return {
        "image": str(config.get("Image") or ""),
        "env": [str(e) for e in (config.get("Env") or [])],
        "ports": _ports_from_cfg(cfg),
        "volumes": volumes,
        "tmpfs": tmpfs,
        "restart": _restart_from_cfg(cfg),
        "network": network,
        "extra_networks": extra_networks,
        "labels": {str(k): str(v) for k, v in labels.items()},
        "command": [str(x) for x in cmd],
        "workdir": str(config.get("WorkingDir") or ""),
        "user": str(config.get("User") or ""),
        "privileged": bool(host.get("Privileged")),
        "cap_add": [str(x) for x in (host.get("CapAdd") or [])],
        "cap_drop": [str(x) for x in (host.get("CapDrop") or [])],
        "devices": _devices_from_cfg(cfg),
        "security_opt": [str(x) for x in (host.get("SecurityOpt") or [])],
        "extra_hosts": [str(x) for x in (host.get("ExtraHosts") or [])],
        "read_only": bool(host.get("ReadonlyRootfs")),
        "tty": bool(config.get("Tty")),
        "open_stdin": bool(config.get("OpenStdin")),
        "init": bool(host.get("Init")),
    }


def _publishes_ports(network: str) -> bool:
    return network not in ("host", "none") and not network.startswith("container:")


def build_run_args(
    name: str,
    image: str,
    *,
    env: list[str] | None = None,
    ports: list[str] | None = None,
    volumes: list[str] | None = None,
    restart: str = "no",
    network: str = "",
    labels: dict[str, str] | None = None,
    command: list[str] | None = None,
    workdir: str = "",
    user: str = "",
    privileged: bool = False,
    cap_add: list[str] | None = None,
    cap_drop: list[str] | None = None,
    devices: list[str] | None = None,
    security_opt: list[str] | None = None,
    extra_hosts: list[str] | None = None,
    read_only: bool = False,
    tty: bool = False,
    open_stdin: bool = False,
    tmpfs: list[str] | None = None,
    init: bool = False,
) -> list[str]:
    """构造 docker run 参数列表（不含开头的 docker）。"""
    args = ["run", "-d", "--name", name]
    if restart and restart != "no":
        args += ["--restart", restart]
    if network:
        args += ["--network", network]
    if privileged:
        args.append("--privileged")
    if read_only:
        args.append("--read-only")
    if init:
        args.append("--init")
    if tty:
        args.append("-t")
    if open_stdin:
        args.append("-i")
    if user:
        args += ["--user", user]
    if workdir:
        args += ["--workdir", workdir]
    for item in env or []:
        args += ["-e", item]
    if _publishes_ports(network):
        for item in ports or []:
            args += ["-p", item]
    for item in volumes or []:
        args += ["-v", item]
    for item in tmpfs or []:
        args += ["--tmpfs", item]
    for key, val in (labels or {}).items():
        args += ["--label", f"{key}={val}"]
    for item in cap_add or []:
        args += ["--cap-add", item]
    for item in cap_drop or []:
        args += ["--cap-drop", item]
    for item in devices or []:
        args += ["--device", item]
    for item in security_opt or []:
        args += ["--security-opt", item]
    for item in extra_hosts or []:
        args += ["--add-host", item]
    args.append(image)
    if command:
        args.extend(command)
    return args


def _spec_run_args(name: str, image: str, spec: dict) -> list[str]:
    return build_run_args(
        name,
        image,
        env=spec.get("env"),
        ports=spec.get("ports"),
        volumes=spec.get("volumes"),
        tmpfs=spec.get("tmpfs"),
        restart=spec.get("restart") or "no",
        network=spec.get("network") or "",
        labels=spec.get("labels"),
        command=spec.get("command"),
        workdir=spec.get("workdir") or "",
        user=spec.get("user") or "",
        privileged=bool(spec.get("privileged")),
        cap_add=spec.get("cap_add"),
        cap_drop=spec.get("cap_drop"),
        devices=spec.get("devices"),
        security_opt=spec.get("security_opt"),
        extra_hosts=spec.get("extra_hosts"),
        read_only=bool(spec.get("read_only")),
        tty=bool(spec.get("tty")),
        open_stdin=bool(spec.get("open_stdin")),
        init=bool(spec.get("init")),
    )


def _run_cmd(args: list[str]) -> str:
    return "docker " + " ".join(shlex.quote(a) for a in args)


# ====================================================================== 部署 / 升级 / 替换
def validate_deploy_spec(spec: dict) -> dict:
    name = validate_name(spec.get("name"))
    image = validate_image(spec.get("image"))
    ports = parse_ports_spec(spec.get("ports"))
    volumes = parse_volumes_spec(spec.get("volumes"))
    env = parse_env_entries(spec.get("env"))
    restart = validate_restart(spec.get("restart") or "unless-stopped")
    network = validate_network(spec.get("network"))
    raw_cmd = spec.get("command")
    if isinstance(raw_cmd, str):
        command = shlex.split(raw_cmd) if raw_cmd.strip() else []
    elif raw_cmd:
        command = [str(x) for x in raw_cmd]
    else:
        command = []
    return {
        "name": name,
        "image": image,
        "ports": ports,
        "volumes": volumes,
        "env": env,
        "restart": restart,
        "network": network,
        "command": command,
    }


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

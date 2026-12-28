"""从 docker inspect 结果还原容器配置并构造 docker run 参数（纯函数，不访问 SSH）。"""

from __future__ import annotations

import shlex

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

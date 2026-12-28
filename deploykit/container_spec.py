"""Docker 容器参数校验与解析（纯函数，不访问 SSH）。

包含容器名/镜像/标签/网络/重启策略校验，端口/卷/环境变量解析，
以及批量部署文本与 JSON 规格校验。
"""

from __future__ import annotations

import re
import shlex
from typing import Any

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


def validate_names(names: Any) -> list[str]:
    """校验并去重容器名列表（保持顺序）；支持逗号分隔字符串。"""
    if isinstance(names, str):
        raw = [x.strip() for x in names.split(",") if x.strip()]
    elif isinstance(names, (list, tuple)):
        raw = [str(x).strip() for x in names if str(x).strip()]
    else:
        raw = []
    if not raw:
        raise ValueError("请至少选择一个容器")
    out: list[str] = []
    for n in raw:
        v = validate_name(n)
        if v not in out:
            out.append(v)
    return out


def parse_bulk_specs(text: str) -> list[dict]:
    """解析批量部署文本：每行一个容器，字段用 | 分隔（后 5 个可省略）：

        容器名 | 镜像 | 端口 | 卷 | 环境变量(; 分隔 KEY=VALUE) | 重启策略 | 网络

    空行和 # 开头的行会被忽略。
    """
    specs: list[dict] = []
    for lineno, raw in enumerate((text or "").splitlines(), 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        parts = [p.strip() for p in line.split("|")]
        if len(parts) < 2:
            raise ValueError(f"第 {lineno} 行格式错误: 至少需要「容器名 | 镜像」（字段用 | 分隔）")
        if len(parts) > 7:
            raise ValueError(f"第 {lineno} 行字段过多（最多 7 个: 容器名|镜像|端口|卷|环境变量|重启策略|网络）")
        parts += [""] * (7 - len(parts))
        name, image, ports, volumes, env, restart, network = parts
        spec = {
            "name": name,
            "image": image,
            "ports": ports,
            "volumes": volumes,
            "env": [x.strip() for x in env.split(";") if x.strip()],
            "restart": restart or "unless-stopped",
            "network": network,
        }
        try:
            specs.append(validate_deploy_spec(spec))
        except ValueError as e:
            raise ValueError(f"第 {lineno} 行: {e}") from e
    if not specs:
        raise ValueError("没有可部署的容器（每行格式: 容器名 | 镜像 | 端口 | 卷 | 环境变量 | 重启策略 | 网络）")
    names = [s["name"] for s in specs]
    dup = sorted({n for n in names if names.count(n) > 1})
    if dup:
        raise ValueError(f"批量部署中存在重复容器名: {', '.join(dup)}")
    return specs


def validate_spec_list(specs: Any) -> list[dict]:
    """校验批量部署的 spec 列表（GUI 直接传 JSON 数组时用）。"""
    if not isinstance(specs, (list, tuple)) or not specs:
        raise ValueError("请提供至少一个容器配置")
    out: list[dict] = []
    names: list[str] = []
    for i, raw in enumerate(specs, 1):
        if not isinstance(raw, dict):
            raise ValueError(f"第 {i} 项不是对象")
        try:
            spec = validate_deploy_spec(raw)
        except ValueError as e:
            raise ValueError(f"第 {i} 项: {e}") from e
        if spec["name"] in names:
            raise ValueError(f"重复的容器名: {spec['name']}")
        names.append(spec["name"])
        out.append(spec)
    return out

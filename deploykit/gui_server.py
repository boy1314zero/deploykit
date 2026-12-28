"""DeployKit 图形界面服务端：本地 Web UI（仅标准库 + paramiko）。

启动后只监听 127.0.0.1，浏览器访问本地页面即可操作：
连接（密钥/密码）→ 勾选部署环境 → 实时日志 → 端口防护复查 → 可选加固。

安全设计：每个页面会话带随机 X-Token 请求头校验，跨站页面无法读取令牌，避免本地接口被 CSRF 调用。
"""

from __future__ import annotations

import json
import secrets
import threading
import time
import uuid
import webbrowser
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from . import __version__
from .batch import parse_targets
from .checks import FAIL, INFO, PASS, WARN, get_auditors
from .cli import _default_key_path, _parse_ports
from .config import (
    KEYS_DIR,
    PLUGIN_DIR,
    Profile,
    delete_profile,
    encode_password,
    load_profiles,
    relativize_key_path,
    resolve_key_path,
    upsert_profile,
)
from .picker import pick_file
from .containers import (
    ACTIONS as CONTAINER_ACTIONS,
    container_action,
    container_actions,
    container_logs,
    deploy_container,
    deploy_containers,
    list_containers,
    parse_bulk_specs,
    replace_container,
    upgrade_container,
    upgrade_containers,
    validate_deploy_spec,
    validate_image,
    validate_name,
    validate_names,
    validate_spec_list,
    validate_tag,
)
from .core import run_auditors, run_deployers, summarize
from .deployers import DeployContext, get_deployer, get_deployers, inspect_all
from .hardening import apply_firewall_baseline, apply_ssh_hardening
from .ssh import SSHCancelled, SSHError, SSHSession
from .system import collect_resources, detect_system
from .timesync import sync_server_time

HTML_FILE = Path(__file__).with_name("gui_static") / "index.html"
STATS_INTERVAL = 3.0  # 资源占用（内存 / 磁盘）采样间隔（秒）
_SERVER_FILE = Path(__file__).resolve()
# 本进程启动时加载的代码版本（服务端文件修改时间）；页面据此判断磁盘上的代码是否已更新但进程未重启
SERVER_BUILD = int(_SERVER_FILE.stat().st_mtime)
STALE_HINT = "接口不存在：服务端可能仍在运行旧代码，请关闭并重新启动 DeployKit GUI"
BATCH_ACTIONS = {"detect": "批量检测", "audit": "批量复查", "deploy": "批量部署", "synctime": "批量同步时间"}


def _source_build() -> int:
    try:
        return int(_SERVER_FILE.stat().st_mtime)
    except OSError:
        return SERVER_BUILD


class _LogStream:
    """把远端流式输出按行写入 AppState 日志。"""

    def __init__(self, state: "AppState"):
        self.state = state
        self.buf = ""

    def __call__(self, text: str) -> None:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.rstrip("\r")
            if line.strip():
                self.state.log("remote", line)

    def flush(self) -> None:
        if self.buf.strip():
            self.state.log("remote", self.buf.strip())
        self.buf = ""


class _PrefixedStream:
    """批量模式下把远端流式输出按行写入日志，并带上主机前缀。"""

    def __init__(self, state: "AppState", prefix: str):
        self.state = state
        self.prefix = prefix
        self.buf = ""

    def __call__(self, text: str) -> None:
        self.buf += text
        while "\n" in self.buf:
            line, self.buf = self.buf.split("\n", 1)
            line = line.rstrip("\r")
            if line.strip():
                self.state.log("remote", f"[{self.prefix}] {line}")

    def flush(self) -> None:
        if self.buf.strip():
            self.state.log("remote", f"[{self.prefix}] {self.buf.strip()}")
        self.buf = ""


class AppState:
    def __init__(self):
        self.lock = threading.RLock()
        self.session: SSHSession | None = None
        self.ctx: DeployContext | None = None
        self.logs: list[dict] = []
        self._seq = 0
        self.job: dict | None = None
        self.detect: dict[str, str | None] = {}
        self.audit: dict | None = None
        self.containers: list[dict] = []
        self.containers_error: str | None = None
        self.container_logs: dict | None = None
        # 批量主机：最近一次批量执行的结果 {action, title, at, running, items: [...]}
        self.batch: dict | None = None
        self._batch_session: SSHSession | None = None
        # 资源占用（内存 / 磁盘）由后台线程定期采样，避免阻塞状态快照
        self.stats: dict | None = None
        self.stats_error: str | None = None
        self.stats_at: float = 0.0
        self.stats_interval: float = STATS_INTERVAL
        self._stats_stop: threading.Event | None = None
        self._stats_thread: threading.Thread | None = None
        self.stream = _LogStream(self)

    # ------------------------------------------------------------------ 日志
    def log(self, level: str, text: str) -> None:
        with self.lock:
            self._seq += 1
            self.logs.append(
                {"seq": self._seq, "t": time.strftime("%H:%M:%S"), "level": level, "text": str(text)}
            )
            if len(self.logs) > 3000:
                self.logs = self.logs[-2000:]

    def _logs_since(self, seq: int) -> tuple[list[dict], int]:
        with self.lock:
            return [x for x in self.logs if x["seq"] > seq], self._seq

    # ------------------------------------------------------------------ 状态快照
    def snapshot(self, since: int) -> dict:
        with self.lock:
            logs, seq = self._logs_since(since)
            profiles = load_profiles()
            # 快照里复制可变对象（job / batch），避免返回后在锁外序列化时被后台线程改写导致状态不一致
            job_snap = dict(self.job) if self.job is not None else None
            batch_snap = None
            if self.batch is not None:
                batch_snap = {**self.batch, "items": [dict(x) for x in self.batch.get("items", [])]}
            connected = self.session is not None and self.ctx is not None
            system = None
            target = None
            ssh_port = None
            if connected:
                target = self.session.target
                si = self.ctx.system
                system = {
                    "hostname": si.hostname,
                    "os_name": si.os_name,
                    "distro_id": si.distro_id,
                    "version_id": si.version_id,
                    "family": si.family,
                    "pkg": si.pkg,
                    "init": si.init,
                    "arch": si.arch,
                    "kernel": si.kernel,
                }
                ssh_port = self.ctx.options.get("ssh_port")
            return {
                "version": __version__,
                "connected": connected,
                "target": target,
                "system": system,
                "stats": dict(self.stats) if self.stats else None,
                "stats_error": self.stats_error,
                "stats_at": self.stats_at,
                "ssh_port": ssh_port,
                "deployers": [
                    {
                        "id": d.id,
                        "name": d.name,
                        "description": d.description,
                        "installed": bool(self.detect.get(d.id, {}).get("installed")),
                        "version": self.detect.get(d.id, {}).get("version"),
                        "running": self.detect.get(d.id, {}).get("running"),
                        "unit": self.detect.get(d.id, {}).get("unit"),
                        "versions": d.version_choices(),
                        "default_version": d.default_version,
                    }
                    for d in get_deployers()
                ],
                "auditors": [{"id": a.id, "name": a.name} for a in get_auditors()],
                "profiles": [
                    {
                        "name": p.name,
                        "host": p.host,
                        "port": p.port,
                        "user": p.user,
                        "auth": p.auth,
                        "key_path": p.key_path,
                        "has_password": bool(p.password_enc),
                    }
                    for p in profiles.values()
                ],
                "logs": logs,
                "log_seq": seq,
                "job": job_snap,
                "audit": self.audit,
                "containers": self.containers,
                "containers_error": self.containers_error,
                "container_logs": self.container_logs,
                "docker_installed": bool(self.detect.get("docker", {}).get("installed")),
                "batch": batch_snap,
                "default_key": _default_key_path(),
                "plugin_dir": str(PLUGIN_DIR),
            }

    # ------------------------------------------------------------------ 连接管理
    def disconnect(self) -> None:
        self._stop_stats_sampler()
        with self.lock:
            s = self.session
            self.session = None
            self.ctx = None
            self.detect = {}
            self.audit = None
            self.containers = []
            self.containers_error = None
            self.container_logs = None
            self.stats = None
            self.stats_error = None
            self.stats_at = 0.0
        if s is not None:
            try:
                s.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ 资源采样
    def _start_stats_sampler(self) -> None:
        self._stop_stats_sampler()
        stop = threading.Event()
        self._stats_stop = stop
        t = threading.Thread(target=self._stats_loop, args=(stop,), daemon=True, name="deploykit-stats")
        self._stats_thread = t
        t.start()

    def _stop_stats_sampler(self) -> None:
        stop = self._stats_stop
        self._stats_stop = None
        if stop is not None:
            stop.set()

    def _stats_loop(self, stop: threading.Event) -> None:
        interval = max(float(self.stats_interval or STATS_INTERVAL), 0.1)
        while not stop.is_set():
            with self.lock:
                session = self.session
                busy = self._job_running()
            if session is None:
                break
            if not busy:
                try:
                    stats = collect_resources(session)
                except Exception as e:
                    with self.lock:
                        if self.session is session:
                            self.stats_error = str(e)
                else:
                    with self.lock:
                        if self.session is session:
                            self.stats = stats.as_dict()
                            self.stats_error = None
                            self.stats_at = time.time()
            stop.wait(interval)

    def _job_running(self) -> bool:
        return bool(self.job and self.job.get("running"))

    def connect(self, data: dict) -> dict:
        if self._job_running():
            return {"ok": False, "error": "任务执行中，无法切换连接"}
        self.disconnect()

        host = str(data.get("host") or "").strip()
        if not host:
            return {"ok": False, "error": "请填写服务器地址"}
        try:
            port = int(data.get("port") or 22)
        except (TypeError, ValueError):
            return {"ok": False, "error": "端口必须是数字"}
        user = str(data.get("user") or "root").strip() or "root"
        auth = data.get("auth") if data.get("auth") in ("key", "password") else "key"
        key_path = str(data.get("key_path") or "").strip()
        password = data.get("password") or None
        sudo_password = data.get("sudo_password") or None

        # 密码留空时尝试使用已保存配置里的密码
        if auth == "password" and password is None:
            password = self._saved_password(host, port, user)
            if password is None:
                return {"ok": False, "error": "请输入登录密码"}
        if auth == "key" and not key_path:
            key_path = _default_key_path()
            if not key_path:
                return {"ok": False, "error": "请填写私钥路径"}

        session = SSHSession(
            host=host,
            port=port,
            user=user,
            auth=auth,
            key_path=key_path,
            password=password,
            sudo_password=sudo_password,
            on_output=self.stream,
            timeout=15,
        )
        self.log("info", f"正在连接 {session.target} ...")
        try:
            session.connect()
        except SSHError as e:
            self.log("err", str(e))
            return {"ok": False, "error": str(e)}
        self.log("ok", "SSH 连接成功")

        try:
            system = detect_system(session)
        except SSHError as e:
            session.close()
            self.log("err", f"系统探测失败: {e}")
            return {"ok": False, "error": f"系统探测失败: {e}"}
        ctx = DeployContext(ssh=session, system=system, options={"mirror": "none"}, log=lambda m: self.log("info", m))
        self.log("ok", f"系统: {system.summary()}")
        with self.lock:
            self.session = session
            self.ctx = ctx
            self.detect = {}
            self.audit = None
            self.stats = None
            self.stats_error = None
            self.stats_at = 0.0

        self.log("info", "正在探测已安装环境 ...")
        probes = {p["id"]: p for p in inspect_all(ctx)}
        with self.lock:
            self.detect = probes
        self._log_inventory(probes)
        if probes.get("docker", {}).get("installed"):
            self.log("info", "正在获取 Docker 容器列表 ...")
            items = self.refresh_containers()
            if self.containers_error:
                self.log("warn", f"获取容器列表失败: {self.containers_error}")
            else:
                running = sum(1 for c in items if str(c.get("state", "")).lower() == "running")
                self.log("ok", f"Docker 容器: {len(items)} 个（运行中 {running} 个）")

        if data.get("save_profile"):
            name = str(data.get("profile_name") or "").strip() or f"{user}@{host}"
            prof = Profile(
                name=name,
                host=host,
                port=port,
                user=user,
                auth=auth,
                key_path=relativize_key_path(key_path) if auth == "key" else "",
            )
            if auth == "password" and data.get("save_password") and password:
                prof.password_enc = encode_password(password)
            upsert_profile(prof)
            self.log("ok", f"已保存连接配置: {name}")
        self._start_stats_sampler()
        return {"ok": True}

    # ------------------------------------------------------------------ 后台任务
    @staticmethod
    def _saved_password(host: str, port: int, user: str) -> str | None:
        for p in load_profiles().values():
            if p.host == host and p.port == port and p.user == user and p.auth == "password" and p.password():
                return p.password()
        return None

    def _start_job(self, kind: str, title: str, fn, require_conn: bool = True):
        with self.lock:
            if self._job_running():
                return False, "已有任务正在执行，请稍候"
            if require_conn and (self.session is None or self.ctx is None):
                return False, "尚未连接服务器"
            job = {
                "id": uuid.uuid4().hex[:8],
                "kind": kind,
                "title": title,
                "running": True,
                "error": None,
                "result": None,
                "cancelled": False,
                "cancel_requested": False,
            }
            self.job = job
            s = self.session
        if s is not None and hasattr(s, "clear_cancel"):
            s.clear_cancel()
        threading.Thread(target=self._run_job, args=(job, fn), daemon=True).start()
        return True, job["id"]

    def cancel_job(self):
        """请求取消正在执行的任务：关闭当前活动 SSH 通道，任务线程会收到 SSHCancelled。"""
        with self.lock:
            job = self.job
            if not job or not job.get("running"):
                return False, "当前没有正在执行的任务"
            job["cancel_requested"] = True
            sessions = [self.session, self._batch_session]
        for s in sessions:
            if s is not None and hasattr(s, "cancel"):
                try:
                    s.cancel()
                except Exception:
                    pass
        self.log("warn", f"正在取消任务: {job['title']}（等待当前命令中断）...")
        return True, job["id"]

    def _run_job(self, job: dict, fn) -> None:
        try:
            result = fn()
            with self.lock:
                job["result"] = result
        except SSHCancelled:
            self.log("warn", f"{job['title']}已取消")
            with self.lock:
                job["cancelled"] = True
        except Exception as e:
            self.log("err", f"{job['title']}失败: {e}")
            with self.lock:
                job["error"] = str(e)
        finally:
            self.stream.flush()
            s = self.session
            if s is not None and hasattr(s, "clear_cancel"):
                s.clear_cancel()
            with self.lock:
                job["running"] = False

    def _log_inventory(self, probes: dict) -> None:
        """把环境盘点结果写入日志（已安装的项 + 版本 + 运行状态）。"""
        installed = [p for p in probes.values() if p.get("installed")]
        if not installed:
            self.log("info", f"环境检测: 未发现已安装的环境（0/{len(probes)}），可按需部署")
            return
        parts = []
        for p in installed:
            tag = "运行中" if p.get("running") is True else ("未启动" if p.get("running") is False else "")
            ver = f" {p['version']}" if p.get("version") else ""
            parts.append(f"{p['id']}{ver}" + (f"（{tag}）" if tag else ""))
        self.log("ok", f"环境检测: 已安装 {len(installed)}/{len(probes)} 项 → " + "；".join(parts))
        self.log("info", "已安装的环境在部署时会自动跳过安装，只做必要的收尾配置")

    def _refresh_detect(self) -> None:
        ctx = self.ctx
        if ctx is None:
            return
        probes = {p["id"]: p for p in inspect_all(ctx)}
        with self.lock:
            self.detect = probes

    # ------------------------------------------------------------------ 容器管理
    def refresh_containers(self) -> list[dict]:
        ctx = self.ctx
        if ctx is None:
            return []
        try:
            items = list_containers(ctx)
            with self.lock:
                self.containers = items
                self.containers_error = None
            return items
        except Exception as e:
            with self.lock:
                self.containers = []
                self.containers_error = str(e)
            return []

    def _start_container_job(self, title: str, fn):
        ctx = self.ctx

        def wrapped():
            result = fn(ctx)
            self.refresh_containers()
            return result

        return self._start_job("container", title, wrapped)

    def start_container_refresh(self):
        ctx = self.ctx

        def fn():
            items = self.refresh_containers()
            if self.containers_error:
                raise RuntimeError(self.containers_error)
            self.log("ok", f"容器列表已刷新: {len(items)} 个")
            return {"containers": items}

        return self._start_job("containers", "刷新容器列表", fn)

    def start_container_deploy(self, spec: dict):
        def fn(ctx):
            self.log("info", f"部署容器: {spec.get('name')}（镜像 {spec.get('image')}）")
            res = deploy_container(ctx, spec)
            self.log("ok", f"容器已部署并启动: {res.get('name')}（{res.get('image')}）")
            return res

        return self._start_container_job("部署容器", fn)

    def start_container_upgrade(self, name: str, image: str = "", tag: str = "", force: bool = False):
        def fn(ctx):
            self.log("info", f"升级容器: {name}")
            res = upgrade_container(ctx, name, image=image or None, tag=tag or None, force=force)
            if res.get("changed"):
                self.log("ok", f"容器 {name} 已升级: {res.get('old_image')} → {res.get('new_image')}")
            else:
                self.log("info", f"容器 {name} 镜像已是最新，无需升级")
            return res

        return self._start_container_job("升级容器", fn)

    def start_container_replace(self, name: str, **kwargs):
        def fn(ctx):
            self.log("info", f"替换容器: {name}")
            res = replace_container(ctx, name, **kwargs)
            self.log("ok", f"容器 {name} 替换完成: {res.get('new_image')}")
            return res

        return self._start_container_job("替换容器", fn)

    def start_container_action(self, name: str, action: str):
        labels = {"start": "启动", "stop": "停止", "restart": "重启", "rm": "删除"}
        label = labels.get(action, action)

        def fn(ctx):
            res = container_action(ctx, name, action)
            self.log("ok", f"容器 {name} 已{label}")
            return res

        return self._start_container_job(f"容器{label}", fn)

    def start_container_deploy_many(self, specs: list[dict]):
        def fn(ctx):
            return deploy_containers(ctx, specs)

        return self._start_container_job(f"批量部署容器（{len(specs)} 个）", fn)

    def start_container_upgrade_many(self, names: list[str], image: str = "", tag: str = "", force: bool = False):
        def fn(ctx):
            return upgrade_containers(ctx, names, image=image or None, tag=tag or None, force=force)

        return self._start_container_job(f"批量升级容器（{len(names)} 个）", fn)

    def start_container_action_many(self, names: list[str], action: str):
        labels = {"start": "启动", "stop": "停止", "restart": "重启", "rm": "删除"}
        label = labels.get(action, action)

        def fn(ctx):
            return container_actions(ctx, names, action)

        return self._start_container_job(f"批量{label}容器（{len(names)} 个）", fn)

    def fetch_container_logs(self, name: str, tail: int = 200) -> dict:
        ctx = self.ctx
        if ctx is None:
            return {"ok": False, "error": "尚未连接服务器"}
        try:
            name = validate_name(name)
            text = container_logs(ctx, name, tail)
        except Exception as e:
            return {"ok": False, "error": str(e)}
        res = {"name": name, "text": text, "at": time.strftime("%H:%M:%S")}
        with self.lock:
            self.container_logs = res
        return {"ok": True, **res}

    def _do_audit(self, ctx: DeployContext) -> dict:
        findings = run_auditors(ctx)
        res = {
            "findings": [f.__dict__ for f in findings],
            "counts": summarize(findings),
            "at": time.strftime("%Y-%m-%d %H:%M:%S"),
        }
        with self.lock:
            self.audit = res
        return res

    def start_deploy(self, ids: list[str], mirror: str, node_major: str = "24", versions: dict | None = None):
        ctx = self.ctx
        versions = versions if isinstance(versions, dict) else {}

        def fn():
            ctx.options["mirror"] = "cn" if mirror == "cn" else "none"
            chosen_node = str(versions.get("nodejs") or node_major or "24")
            ctx.options["node_major"] = chosen_node
            for did, raw in versions.items():
                d = get_deployer(did)
                if d is None or not d.version_options:
                    continue
                val = str(raw or "").strip()
                if not d.is_valid_version(val):
                    continue
                ctx.options[d.version_key] = val
            if "nodejs" in versions:
                ctx.options["nodejs_version"] = str(versions.get("nodejs") or "").strip()
            outcomes = run_deployers(ctx, ids, notify=lambda lvl, txt: self.log(lvl, txt))
            self._refresh_detect()
            if self.detect.get("docker", {}).get("installed"):
                self.refresh_containers()
            return {"outcomes": [o.as_dict() for o in outcomes]}

        return self._start_job("deploy", "部署环境", fn)

    # ------------------------------------------------------------------ 批量主机
    def _batch_options(self, params: dict) -> dict:
        opts = {
            "mirror": "cn" if params.get("mirror") == "cn" else "none",
            "node_major": str(params.get("node_major") or "24"),
        }
        versions = params.get("versions") if isinstance(params.get("versions"), dict) else {}
        for did, raw in versions.items():
            d = get_deployer(did)
            if d is None or not d.version_options:
                continue
            val = str(raw or "").strip()
            if not d.is_valid_version(val):
                continue
            opts[d.version_key] = val
        if "nodejs" in versions:
            opts["nodejs_version"] = str(versions.get("nodejs") or "").strip()
        return opts

    def start_batch(self, action: str, targets_text: str, params: dict | None = None):
        """批量执行：依次连接每台主机并执行同一动作，逐台记录结果（单台失败不影响其余主机）。"""
        action = str(action or "").strip().lower()
        if action not in BATCH_ACTIONS:
            return False, f"不支持的批量操作: {action}"
        try:
            targets = parse_targets(targets_text)
        except ValueError as e:
            return False, str(e)
        params = params if isinstance(params, dict) else {}
        auth = params.get("auth") if params.get("auth") in ("key", "password") else "key"
        user_default = str(params.get("user") or "root").strip() or "root"
        try:
            port_default = int(params.get("port") or 22)
        except (TypeError, ValueError):
            port_default = 22
        key_path = str(params.get("key_path") or "").strip()
        if auth == "key" and not key_path:
            key_path = _default_key_path()
            if not key_path:
                return False, "请填写私钥路径"
        password = params.get("password") or None
        sudo_password = params.get("sudo_password") or None
        ids = params.get("ids") if isinstance(params.get("ids"), list) else []
        hwclock = bool(params.get("hwclock", True))
        title = BATCH_ACTIONS[action]

        def fn():
            results: list[dict] = []
            batch = {
                "action": action,
                "title": title,
                "at": time.strftime("%Y-%m-%d %H:%M:%S"),
                "running": True,
                "cancelled": False,
                "items": results,
            }
            with self.lock:
                self.batch = batch
            cancelled = False
            try:
                for t in targets:
                    label = t.label(default_user=user_default, default_port=port_default)
                    with self.lock:
                        if self.job and self.job.get("cancel_requested"):
                            cancelled = True
                    if cancelled:
                        break
                    host, port, user = t.host, t.port or port_default, t.user or user_default
                    item = {"target": label, "host": host, "ok": False, "error": None, "detail": ""}
                    with self.lock:
                        results.append(item)
                    self.log("step", f"[{label}] 开始{title} ...")
                    session = None
                    stream = _PrefixedStream(self, label)
                    try:
                        pw = password
                        if auth == "password" and not pw:
                            pw = self._saved_password(host, port, user)
                        if auth == "password" and not pw:
                            raise SSHError("未提供登录密码（且没有已保存的密码）")
                        session = SSHSession(
                            host=host,
                            port=port,
                            user=user,
                            auth=auth,
                            key_path=key_path,
                            password=pw,
                            sudo_password=sudo_password,
                            on_output=stream,
                            timeout=15,
                        )
                        with self.lock:
                            self._batch_session = session
                        session.connect()
                        self.log("ok", f"[{label}] SSH 连接成功")
                        system = detect_system(session)
                        ctx = DeployContext(
                            ssh=session,
                            system=system,
                            options=self._batch_options(params),
                            log=lambda m, lab=label: self.log("info", f"[{lab}] {m}"),
                        )
                        if action == "detect":
                            probes = inspect_all(ctx)
                            installed = [p["id"] for p in probes if p.get("installed")]
                            item["detail"] = f"{system.os_name} | 已安装 {len(installed)}/{len(probes)}" + (
                                "（" + "、".join(installed) + "）" if installed else ""
                            )
                            item["system"] = {"os_name": system.os_name, "hostname": system.hostname, "kernel": system.kernel}
                            item["ok"] = True
                        elif action == "audit":
                            findings = run_auditors(ctx)
                            counts = summarize(findings)
                            item["counts"] = counts
                            item["findings"] = [f.__dict__ for f in findings]
                            item["detail"] = (
                                f"通过 {counts[PASS]} / 警告 {counts[WARN]} / 失败 {counts[FAIL]} / 信息 {counts[INFO]}"
                            )
                            item["ok"] = counts[FAIL] == 0
                            if not item["ok"]:
                                item["error"] = f"{counts[FAIL]} 项复查未通过"
                        elif action == "deploy":
                            outcomes = run_deployers(
                                ctx, ids, notify=lambda lvl, txt, lab=label: self.log(lvl, f"[{lab}] {txt}")
                            )
                            ok_n = sum(1 for o in outcomes if o.ok)
                            rb_n = sum(1 for o in outcomes if o.rolled_back)
                            item["outcomes"] = [o.as_dict() for o in outcomes]
                            item["detail"] = f"部署成功 {ok_n}/{len(outcomes)}" + (
                                f"，{rb_n} 项已自动回滚" if rb_n else ""
                            )
                            failed = [o for o in outcomes if not o.ok]
                            item["ok"] = not failed
                            if failed:
                                item["error"] = "；".join(f"{o.name}: {o.message}" for o in failed)[:300]
                        elif action == "synctime":
                            res = sync_server_time(ctx, write_hwclock=hwclock)
                            item["result"] = res.as_dict()
                            item["detail"] = res.summary()
                            item["ok"] = True
                        stream.flush()
                    except SSHCancelled:
                        item["error"] = "已取消"
                        cancelled = True
                        self.log("warn", f"[{label}] 已取消")
                    except Exception as e:
                        item["error"] = str(e)
                        self.log("err", f"[{label}] 失败: {e}")
                    finally:
                        stream.flush()
                        if session is not None:
                            try:
                                session.close()
                            except Exception:
                                pass
                        with self.lock:
                            if self._batch_session is session:
                                self._batch_session = None
                    if cancelled:
                        break
            finally:
                with self.lock:
                    batch["running"] = False
                    batch["cancelled"] = cancelled
                ok_n = sum(1 for x in results if x["ok"])
                self.log(
                    "ok" if ok_n == len(results) and not cancelled else "warn",
                    f"{title}结束: 成功 {ok_n} / 共 {len(results)} 台" + ("（已取消）" if cancelled else ""),
                )
            return {"items": results, "ok_count": ok_n, "total": len(results), "cancelled": cancelled}

        return self._start_job("batch", title, fn, require_conn=False)

    def start_audit(self):
        ctx = self.ctx

        def fn():
            self.log("info", "开始端口防护复查 ...")
            res = self._do_audit(ctx)
            c = res["counts"]
            self.log("ok", f"复查完成: {c[PASS]} 通过 / {c[WARN]} 警告 / {c[FAIL]} 失败 / {c[INFO]} 信息")
            return res

        return self._start_job("audit", "端口防护复查", fn)

    def start_harden(self, firewall: bool, ssh: bool, allow_ports: list[int]):
        ctx = self.ctx

        def fn():
            notes: list[str] = []
            if firewall:
                self.log("info", "应用防火墙基线加固 ...")
                notes += apply_firewall_baseline(ctx, allow_ports)
            if ssh:
                self.log("info", "应用 SSH 加固 ...")
                notes += apply_ssh_hardening(ctx, disable_password_auth=True)
            self.log("info", "加固完成，重新复查 ...")
            res = self._do_audit(ctx)
            res["notes"] = notes
            c = res["counts"]
            self.log("ok", f"加固后复查: {c[PASS]} 通过 / {c[WARN]} 警告 / {c[FAIL]} 失败 / {c[INFO]} 信息")
            return {"notes": notes, "audit": res}

        return self._start_job("harden", "基础加固", fn)

    def start_time_sync(self, hwclock: bool = True):
        ctx = self.ctx

        def fn():
            self.log("info", "开始同步服务器时间（以本机当前时间为准） ...")
            res = sync_server_time(ctx, write_hwclock=bool(hwclock))
            if res.changed:
                self.log("ok", f"服务器时间已同步: 偏差 {res.drift_before:+d} 秒 → {res.drift_after:+d} 秒")
            else:
                self.log("info", f"服务器时间与本机一致（偏差 {res.drift_before:+d} 秒），无需校准")
            return res.as_dict()

        return self._start_job("timesync", "同步服务器时间", fn)


def _check_versions(versions: dict) -> str | None:
    """校验版本选择（与 CLI 同规则），返回错误信息或 None。"""
    for did, raw in versions.items():
        d = get_deployer(did)
        if d is None:
            return f"未知部署项: {did}"
        val = str(raw or "").strip()
        if not val:
            continue
        if not d.version_options:
            return f"{d.name}（{d.id}）不支持指定版本"
        if not d.is_valid_version(val):
            allowed = " / ".join(v for v, _ in d.version_options)
            return f"{d.id} 不支持的版本 {val}，可选: {allowed}"
    return None


class Handler(BaseHTTPRequestHandler):
    server_version = "DeployKitGUI/" + __version__

    def log_message(self, fmt, *args):  # 静默访问日志
        pass

    @property
    def state(self) -> AppState:
        return self.server.state  # type: ignore[attr-defined]

    # ------------------------------------------------------------------ 输出
    def _send(self, code: int, body: bytes, ctype: str) -> None:
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.send_header("X-Content-Type-Options", "nosniff")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _json(self, obj, code: int = 200) -> None:
        self._send(code, json.dumps(obj, ensure_ascii=False).encode("utf-8"), "application/json; charset=utf-8")

    # ------------------------------------------------------------------ GET
    def do_GET(self) -> None:
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            try:
                html = (  # type: ignore[attr-defined]
                    HTML_FILE.read_text(encoding="utf-8")
                    .replace("__TOKEN__", self.server.token)
                    .replace("__BUILD__", str(SERVER_BUILD))
                )
            except OSError:
                self._send(500, b"index.html missing", "text/plain; charset=utf-8")
                return
            self._send(200, html.encode("utf-8"), "text/html; charset=utf-8")
            return
        if parsed.path == "/api/state":
            qs = parse_qs(parsed.query)
            try:
                since = int(qs.get("since", ["0"])[0] or 0)
            except ValueError:
                since = 0
            snap = self.state.snapshot(since)
            snap["server_build"] = _source_build()
            self._json(snap)
            return
        if parsed.path == "/favicon.ico":
            self._send(204, b"", "image/x-icon")
            return
        self._json({"ok": False, "error": STALE_HINT}, 404)

    # ------------------------------------------------------------------ POST
    def do_POST(self) -> None:
        token = self.headers.get("X-Token", "")
        expected = self.server.token  # type: ignore[attr-defined]
        if not token or not secrets.compare_digest(token, expected):
            self._json({"ok": False, "error": "无效的会话令牌，请刷新页面"}, 403)
            return
        parsed = urlparse(self.path)
        length = int(self.headers.get("Content-Length") or 0)
        raw = self.rfile.read(length) if length > 0 else b"{}"
        try:
            data = json.loads(raw.decode("utf-8") or "{}")
            if not isinstance(data, dict):
                data = {}
        except Exception:
            data = {}

        path = parsed.path
        if path == "/api/connect":
            self._json(self.state.connect(data))
            return
        if path == "/api/disconnect":
            if self.state._job_running():
                self._json({"ok": False, "error": "任务执行中，无法断开"})
                return
            self.state.disconnect()
            self.state.log("info", "已断开连接")
            self._json({"ok": True})
            return
        if path == "/api/deploy":
            ids = data.get("ids") or []
            if not isinstance(ids, list) or not ids:
                self._json({"ok": False, "error": "请先勾选要部署的环境"})
                return
            known = {d.id for d in get_deployers()}
            bad = [i for i in ids if i not in known]
            if bad:
                self._json({"ok": False, "error": f"未知部署项: {', '.join(map(str, bad))}"})
                return
            versions = data.get("versions") or {}
            if not isinstance(versions, dict):
                versions = {}
            err = _check_versions(versions)
            if err:
                self._json({"ok": False, "error": err})
                return
            ok, info = self.state.start_deploy(
                ids, str(data.get("mirror") or "none"), str(data.get("node_major") or "24"), versions
            )
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/audit":
            ok, info = self.state.start_audit()
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/cancel":
            ok, info = self.state.cancel_job()
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/batch":
            action = str(data.get("action") or "").strip().lower()
            if action not in BATCH_ACTIONS:
                self._json({"ok": False, "error": f"不支持的批量操作: {action}"})
                return
            params = {k: data.get(k) for k in ("auth", "user", "port", "key_path", "password", "sudo_password", "mirror", "node_major", "versions", "hwclock")}
            if action == "deploy":
                ids = data.get("ids") or []
                if not isinstance(ids, list) or not ids:
                    self._json({"ok": False, "error": "请先勾选要部署的环境"})
                    return
                known = {d.id for d in get_deployers()}
                bad = [i for i in ids if i not in known]
                if bad:
                    self._json({"ok": False, "error": f"未知部署项: {', '.join(map(str, bad))}"})
                    return
                versions = data.get("versions") or {}
                if not isinstance(versions, dict):
                    versions = {}
                err = _check_versions(versions)
                if err:
                    self._json({"ok": False, "error": err})
                    return
                params["ids"] = ids
                params["versions"] = versions
            ok, info = self.state.start_batch(action, str(data.get("targets") or ""), params)
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/harden":
            firewall = bool(data.get("firewall"))
            ssh = bool(data.get("ssh"))
            if not firewall and not ssh:
                self._json({"ok": False, "error": "未选择任何加固项"})
                return
            ports = _parse_ports(str(data.get("allow_ports") or ""))
            ok, info = self.state.start_harden(firewall, ssh, ports)
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/sync-time":
            ok, info = self.state.start_time_sync(bool(data.get("hwclock", True)))
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/containers/refresh":
            ok, info = self.state.start_container_refresh()
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/containers/deploy":
            try:
                spec = validate_deploy_spec(data)
            except ValueError as e:
                self._json({"ok": False, "error": str(e)})
                return
            ok, info = self.state.start_container_deploy(spec)
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/containers/deploy-bulk":
            try:
                if isinstance(data.get("specs"), list):
                    specs = validate_spec_list(data.get("specs"))
                else:
                    specs = parse_bulk_specs(str(data.get("text") or ""))
            except ValueError as e:
                self._json({"ok": False, "error": str(e)})
                return
            ok, info = self.state.start_container_deploy_many(specs)
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/containers/upgrade":
            raw_names = data.get("names")
            is_batch = isinstance(raw_names, list) and len(raw_names) > 0
            try:
                if is_batch:
                    names = validate_names(raw_names)
                else:
                    names = [validate_name(data.get("name"))]
                image = str(data.get("image") or "").strip()
                tag = str(data.get("tag") or "").strip()
                if image:
                    validate_image(image)
                if tag:
                    validate_tag(tag)
            except ValueError as e:
                self._json({"ok": False, "error": str(e)})
                return
            if is_batch:
                ok, info = self.state.start_container_upgrade_many(names, image, tag, bool(data.get("force")))
            else:
                ok, info = self.state.start_container_upgrade(names[0], image, tag, bool(data.get("force")))
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/containers/replace":
            try:
                name = validate_name(data.get("name"))
                image = str(data.get("image") or "").strip()
                tag = str(data.get("tag") or "").strip()
                if image:
                    validate_image(image)
                if tag:
                    validate_tag(tag)
            except ValueError as e:
                self._json({"ok": False, "error": str(e)})
                return
            kwargs = {}
            if image:
                kwargs["image"] = image
            if tag:
                kwargs["tag"] = tag
            for key in ("env", "ports", "volumes", "command", "network", "restart"):
                val = data.get(key)
                if val:
                    kwargs[key] = val
            ok, info = self.state.start_container_replace(name, **kwargs)
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/containers/action":
            action = str(data.get("action") or "").strip().lower()
            if action not in CONTAINER_ACTIONS:
                self._json({"ok": False, "error": f"不支持的容器操作: {action}"})
                return
            raw_names = data.get("names")
            is_batch = isinstance(raw_names, list) and len(raw_names) > 0
            try:
                if is_batch:
                    names = validate_names(raw_names)
                else:
                    names = [validate_name(data.get("name"))]
            except ValueError as e:
                self._json({"ok": False, "error": str(e)})
                return
            if is_batch:
                ok, info = self.state.start_container_action_many(names, action)
            else:
                ok, info = self.state.start_container_action(names[0], action)
            self._json({"ok": ok, "job": info} if ok else {"ok": False, "error": info})
            return
        if path == "/api/containers/logs":
            try:
                name = validate_name(data.get("name"))
            except ValueError as e:
                self._json({"ok": False, "error": str(e)})
                return
            try:
                tail = int(data.get("tail") or 200)
            except (TypeError, ValueError):
                tail = 200
            self._json(self.state.fetch_container_logs(name, tail))
            return
        if path == "/api/pick-key":
            current = str(data.get("current") or "").strip()
            initial = ""
            if current:
                try:
                    parent = Path(resolve_key_path(current)).parent
                    if parent.is_dir():
                        initial = str(parent)
                except Exception:
                    pass
            if not initial:
                if KEYS_DIR.is_dir():
                    initial = str(KEYS_DIR)
                else:
                    ssh_dir = Path.home() / ".ssh"
                    if ssh_dir.is_dir():
                        initial = str(ssh_dir)
            try:
                selected = pick_file(title="选择 SSH 私钥", initial_dir=initial)
            except Exception as e:
                self._json({"ok": False, "error": str(e)})
                return
            if not selected:
                self._json({"ok": True, "path": "", "cancelled": True})
                return
            self._json({"ok": True, "path": relativize_key_path(selected)})
            return
        if path == "/api/profile/delete":
            name = str(data.get("name") or "").strip()
            deleted = delete_profile(name) if name else False
            self._json({"ok": deleted, "error": None if deleted else "未找到该连接配置"})
            return
        self._json({"ok": False, "error": STALE_HINT}, 404)


class GUIServer(ThreadingHTTPServer):
    daemon_threads = True
    allow_reuse_address = True


def main(argv: list[str] | None = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="deploykit-gui", description="DeployKit 图形界面（本地 Web UI）")
    parser.add_argument("--host", default="127.0.0.1", help="监听地址（默认仅本机 127.0.0.1）")
    parser.add_argument("--port", type=int, default=8765, help="监听端口（默认 8765，被占用时自动换空闲端口）")
    parser.add_argument("--no-browser", action="store_true", help="启动后不自动打开浏览器")
    args = parser.parse_args(argv)

    state = AppState()
    try:
        httpd = GUIServer((args.host, args.port), Handler)
    except OSError:
        httpd = GUIServer((args.host, 0), Handler)
    httpd.state = state  # type: ignore[attr-defined]
    httpd.token = secrets.token_hex(16)  # type: ignore[attr-defined]
    port = httpd.server_address[1]
    url = f"http://{args.host}:{port}/"
    print(f"DeployKit GUI 已启动: {url}", flush=True)
    print("按 Ctrl+C 退出", flush=True)
    if not args.no_browser:
        threading.Timer(0.5, lambda: webbrowser.open(url)).start()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已退出")
    finally:
        state.disconnect()
        httpd.server_close()
    return 0

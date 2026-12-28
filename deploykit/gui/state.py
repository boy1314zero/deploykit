"""GUI 应用状态：SSH 连接、后台任务（部署 / 复查 / 加固 / 容器 / 批量主机）。"""

from __future__ import annotations

import threading
import time
import uuid

from .. import __version__
from ..batch import parse_targets
from ..checks import FAIL, INFO, PASS, WARN, get_auditors
from ..cli import _default_key_path
from ..config import (
    PLUGIN_DIR,
    Profile,
    encode_password,
    load_profiles,
    relativize_key_path,
    upsert_profile,
)
from ..containers import (
    container_logs,
    list_containers,
    parse_bulk_specs,
    replace_container,
    validate_deploy_spec,
    validate_image,
    validate_name,
    validate_names,
    validate_spec_list,
    validate_tag,
)
from ..core import run_auditors, summarize
from ..deployers import DeployContext, get_deployer, get_deployers, inspect_all
from ..hardening import apply_firewall_baseline, apply_ssh_hardening
from ..ssh import SSHCancelled, SSHError, SSHSession
from ..system import detect_system
from .constants import BATCH_ACTIONS, STATS_INTERVAL
from .streams import _LogStream, _PrefixedStream
from .tasks import TaskMixin


def _g():
    """延迟取 gui_server 门面模块，保证测试 patch("deploykit.gui_server.*") 生效。"""
    from .. import gui_server

    return gui_server


class AppState(TaskMixin):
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
                    stats = _g().collect_resources(session)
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

        session = _g().SSHSession(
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
            system = _g().detect_system(session)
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

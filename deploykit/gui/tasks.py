"""GUI 任务实现（混入 AppState）：容器管理、部署、批量主机、复查、加固、时间同步。"""

from __future__ import annotations

import time

from ..batch import parse_targets
from ..checks import FAIL, INFO, PASS, WARN
from ..cli import _default_key_path
from ..containers import (
    container_logs,
    list_containers,
    replace_container,
    validate_name,
)
from ..core import run_auditors, summarize
from ..deployers import DeployContext, get_deployer, inspect_all
from ..hardening import apply_firewall_baseline, apply_ssh_hardening
from ..ssh import SSHCancelled, SSHError, SSHSession
from ..system import detect_system
from .constants import BATCH_ACTIONS
from .streams import _PrefixedStream


def _g():
    """延迟取 gui_server 门面模块，保证测试 patch("deploykit.gui_server.*") 生效。"""
    from .. import gui_server

    return gui_server


class TaskMixin:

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
            res = _g().deploy_container(ctx, spec)
            self.log("ok", f"容器已部署并启动: {res.get('name')}（{res.get('image')}）")
            return res

        return self._start_container_job("部署容器", fn)

    def start_container_upgrade(self, name: str, image: str = "", tag: str = "", force: bool = False):
        def fn(ctx):
            self.log("info", f"升级容器: {name}")
            res = _g().upgrade_container(ctx, name, image=image or None, tag=tag or None, force=force)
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
            res = _g().container_action(ctx, name, action)
            self.log("ok", f"容器 {name} 已{label}")
            return res

        return self._start_container_job(f"容器{label}", fn)

    def start_container_deploy_many(self, specs: list[dict]):
        def fn(ctx):
            return _g().deploy_containers(ctx, specs)

        return self._start_container_job(f"批量部署容器（{len(specs)} 个）", fn)

    def start_container_upgrade_many(self, names: list[str], image: str = "", tag: str = "", force: bool = False):
        def fn(ctx):
            return _g().upgrade_containers(ctx, names, image=image or None, tag=tag or None, force=force)

        return self._start_container_job(f"批量升级容器（{len(names)} 个）", fn)

    def start_container_action_many(self, names: list[str], action: str):
        labels = {"start": "启动", "stop": "停止", "restart": "重启", "rm": "删除"}
        label = labels.get(action, action)

        def fn(ctx):
            return _g().container_actions(ctx, names, action)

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
            outcomes = _g().run_deployers(ctx, ids, notify=lambda lvl, txt: self.log(lvl, txt))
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
                        session = _g().SSHSession(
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
                        system = _g().detect_system(session)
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
                            outcomes = _g().run_deployers(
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
                            res = _g().sync_server_time(ctx, write_hwclock=hwclock)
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
            res = _g().sync_server_time(ctx, write_hwclock=bool(hwclock))
            if res.changed:
                self.log("ok", f"服务器时间已同步: 偏差 {res.drift_before:+d} 秒 → {res.drift_after:+d} 秒")
            else:
                self.log("info", f"服务器时间与本机一致（偏差 {res.drift_before:+d} 秒），无需校准")
            return res.as_dict()

        return self._start_job("timesync", "同步服务器时间", fn)

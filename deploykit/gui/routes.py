"""GUI HTTP 路由：页面、状态快照轮询与全部 POST 接口。"""

from __future__ import annotations

import json
import secrets
from http.server import BaseHTTPRequestHandler
from pathlib import Path
from urllib.parse import parse_qs, urlparse

from .. import __version__
from ..cli import _parse_ports
from ..config import (
    KEYS_DIR,
    delete_profile,
    relativize_key_path,
    resolve_key_path,
)
from ..containers import (
    ACTIONS as CONTAINER_ACTIONS,
    parse_bulk_specs,
    validate_deploy_spec,
    validate_image,
    validate_name,
    validate_names,
    validate_spec_list,
    validate_tag,
)
from ..deployers import get_deployer, get_deployers
from .assets import SERVER_BUILD, _source_build, render_page
from .constants import BATCH_ACTIONS, STALE_HINT
from .security import host_allowed
from .state import AppState


def _g():
    """延迟取 gui_server 门面模块，保证测试 patch("deploykit.gui_server.*") 生效。"""
    from .. import gui_server

    return gui_server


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

    # ------------------------------------------------------------------ Host 校验
    def _host_ok(self) -> bool:
        """只接受指向本机 / 绑定地址的 Host 头，拒绝重复 Host 头与外部域名（防 DNS rebinding）。"""
        values = self.headers.get_all("Host") or []
        if len(values) != 1:
            return False
        bind_host = str(getattr(self.server, "bind_host", "") or "")
        if not bind_host:
            addr = getattr(self.server, "server_address", ("", 0))
            if isinstance(addr, (tuple, list)) and addr:
                bind_host = str(addr[0])
        return host_allowed(values[0], bind_host)

    def _reject_host(self) -> None:
        self._json({"ok": False, "error": "无效的 Host 请求头：仅允许通过本机或绑定地址访问"}, 403)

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
        if not self._host_ok():
            self._reject_host()
            return
        parsed = urlparse(self.path)
        if parsed.path in ("/", "/index.html"):
            try:
                html = render_page(self.server.token)  # type: ignore[attr-defined]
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
        if not self._host_ok():
            self._reject_host()
            return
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
                selected = _g().pick_file(title="选择 SSH 私钥", initial_dir=initial)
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

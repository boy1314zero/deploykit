"""SSH 会话封装：支持密钥 / 密码认证，sudo 提权，流式输出，文件读写。"""

from __future__ import annotations

import base64
import os
import posixpath
import shlex
import socket
import threading
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Optional

import paramiko

from .config import resolve_key_path


class SSHError(RuntimeError):
    pass


class SSHCancelled(RuntimeError):
    """任务被用户取消（关闭了正在执行的远端通道）。刻意不继承 SSHError，避免被部署器的回退逻辑当成普通失败吞掉。"""


@dataclass
class CommandResult:
    rc: int
    out: str

    @property
    def ok(self) -> bool:
        return self.rc == 0


def _load_private_key(path: str, passphrase: Optional[str] = None):
    path = resolve_key_path(path)
    if not os.path.isfile(path):
        raise SSHError(f"私钥文件不存在: {path}")
    last_err: Optional[Exception] = None
    for cls in (paramiko.Ed25519Key, paramiko.RSAKey, paramiko.ECDSAKey):
        loader = getattr(cls, "from_path", None) or getattr(cls, "from_private_path", None)
        if loader is None:
            continue
        try:
            return loader(path, password=passphrase)
        except paramiko.PasswordRequiredException:
            raise
        except Exception as e:  # 类型不匹配，换下一种
            last_err = e
    raise SSHError(f"无法解析私钥 {path}: {last_err}")


class SSHSession:
    def __init__(
        self,
        host: str,
        port: int = 22,
        user: str = "root",
        auth: str = "key",
        key_path: str = "",
        password: Optional[str] = None,
        key_passphrase: Optional[str] = None,
        sudo_password: Optional[str] = None,
        on_output: Optional[Callable[[str], None]] = None,
        prompt_password: Optional[Callable[[str], str]] = None,
        prompt_passphrase: Optional[Callable[[str], str]] = None,
        prompt_sudo: Optional[Callable[[str], str]] = None,
        timeout: int = 15,
        keepalive: int = 30,
    ):
        self.host = host
        self.port = int(port)
        self.user = user
        self.auth = auth
        self.key_path = key_path
        self.password = password
        self.key_passphrase = key_passphrase
        self.sudo_password = sudo_password
        self.on_output = on_output
        self.prompt_password = prompt_password
        self.prompt_passphrase = prompt_passphrase
        self.prompt_sudo = prompt_sudo
        self.timeout = timeout
        self.keepalive = keepalive
        self._client: Optional[paramiko.SSHClient] = None
        self._sudo_checked = False
        self._sudo_needs_password = False
        # 任务取消：cancel() 关闭当前活动通道，_exec 在循环里检测到标记后抛出 SSHCancelled（一次性消费）
        self._cancel = threading.Event()
        self._chan_lock = threading.Lock()
        self._active_chan = None
        self.cancelled = False

    def clear_cancel(self) -> None:
        """开始新任务前清除取消标记。"""
        self._cancel.clear()
        self.cancelled = False

    def cancel(self) -> None:
        """请求取消当前正在执行的远端命令：立即关闭活动通道，使阻塞中的 run/run_script 抛出 SSHCancelled。"""
        self._cancel.set()
        with self._chan_lock:
            chan = self._active_chan
        if chan is not None:
            try:
                chan.close()
            except Exception:
                pass

    # ------------------------------------------------------------------ 连接
    def connect(self) -> None:
        client = paramiko.SSHClient()
        client.set_missing_host_key_policy(paramiko.AutoAddPolicy())
        kwargs = dict(
            hostname=self.host,
            port=self.port,
            username=self.user,
            timeout=self.timeout,
            banner_timeout=self.timeout,
            auth_timeout=self.timeout,
        )
        try:
            if self.auth == "key":
                try:
                    key = _load_private_key(self.key_path, self.key_passphrase)
                except paramiko.PasswordRequiredException:
                    if self.key_passphrase is None and self.prompt_passphrase:
                        self.key_passphrase = self.prompt_passphrase(
                            f"私钥 {os.path.basename(self.key_path)} 的口令: "
                        )
                        key = _load_private_key(self.key_path, self.key_passphrase)
                    else:
                        raise SSHError("私钥已加密，需要口令")
                client.connect(pkey=key, look_for_keys=False, allow_agent=False, **kwargs)
            else:
                pw = self.password
                if pw is None:
                    if not self.prompt_password:
                        raise SSHError("密码认证需要登录密码（--password 或 DEPLOYKIT_PASSWORD）")
                    pw = self.prompt_password(f"{self.user}@{self.host} 的登录密码: ")
                    self.password = pw
                client.connect(password=pw, look_for_keys=False, allow_agent=False, **kwargs)
        except paramiko.AuthenticationException as e:
            raise SSHError(f"认证失败（{self.auth}）: 用户名、密钥或密码不正确") from e
        except SSHError:
            raise
        except (paramiko.SSHException, socket.timeout, OSError) as e:
            raise SSHError(f"连接 {self.host}:{self.port} 失败: {e}") from e
        transport = client.get_transport()
        if transport is not None:
            transport.set_keepalive(self.keepalive)
        self._client = client

    def close(self) -> None:
        if self._client is not None:
            try:
                self._client.close()
            except Exception:
                pass
            self._client = None

    def __enter__(self) -> "SSHSession":
        self.connect()
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    @property
    def is_root(self) -> bool:
        return self.user == "root"

    @property
    def target(self) -> str:
        return f"{self.user}@{self.host}:{self.port}"

    # ------------------------------------------------------------------ 底层执行
    def _exec(self, command: str, stdin_data: Optional[str] = None, timeout: int = 1800, quiet: bool = False):
        if self._client is None:
            raise SSHError("SSH 尚未连接")
        transport = self._client.get_transport()
        if transport is None or not transport.is_active():
            raise SSHError("SSH 连接已断开")
        chan = transport.open_session()
        with self._chan_lock:
            self._active_chan = chan
        try:
            try:
                chan.settimeout(0.0)
                chan.exec_command(command)
            except Exception as e:
                raise SSHError(f"执行命令失败: {e}") from e
            if stdin_data is not None:
                try:
                    chan.sendall((stdin_data + "\n").encode("utf-8"))
                    chan.shutdown_write()
                except Exception:
                    pass
            out = bytearray()
            deadline = time.time() + timeout
            stream_on = self.on_output is not None and not quiet
            cancelled = False
            while True:
                if self._cancel.is_set():
                    cancelled = True
                    break
                chunk = b""
                try:
                    if chan.recv_ready():
                        chunk = chan.recv(65536)
                    elif chan.recv_stderr_ready():
                        chunk = chan.recv_stderr(65536)
                except (socket.timeout, TimeoutError):
                    chunk = b""
                except Exception:
                    if self._cancel.is_set() or getattr(chan, "closed", False):
                        cancelled = self._cancel.is_set()
                        break
                    raise
                if chunk:
                    out.extend(chunk)
                    if stream_on:
                        self.on_output(chunk.decode("utf-8", "replace"))
                    continue
                if chan.exit_status_ready():
                    try:
                        while chan.recv_ready():
                            data = chan.recv(65536)
                            out.extend(data)
                            if stream_on:
                                self.on_output(data.decode("utf-8", "replace"))
                        while chan.recv_stderr_ready():
                            data = chan.recv_stderr(65536)
                            out.extend(data)
                            if stream_on:
                                self.on_output(data.decode("utf-8", "replace"))
                    except Exception:
                        pass
                    break
                if time.time() > deadline:
                    raise SSHError(f"命令执行超时（>{timeout}s）: {command[:80]}")
                time.sleep(0.02)
            if cancelled or self._cancel.is_set():
                # 一次性消费取消标记：随后执行的回滚命令可以继续跑，直到用户再次取消
                self._cancel.clear()
                self.cancelled = True
                raise SSHCancelled("任务已取消")
            rc = chan.recv_exit_status()
        finally:
            with self._chan_lock:
                if self._active_chan is chan:
                    self._active_chan = None
            try:
                chan.close()
            except Exception:
                pass
        if stream_on:
            self.on_output("\n")  # 触发行缓冲 flush
        return rc, out.decode("utf-8", "replace")

    # ------------------------------------------------------------------ sudo
    def ensure_sudo(self) -> bool:
        """确保 sudo 可用。返回 True 表示需要密码。root 用户永远返回 False。"""
        if self.is_root:
            return False
        if self._sudo_checked:
            return self._sudo_needs_password
        rc, _ = self._exec("sudo -n true 2>/dev/null", timeout=30, quiet=True)
        self._sudo_checked = True
        if rc == 0:
            self._sudo_needs_password = False
            return False
        pw = self.sudo_password
        if pw is None and self.prompt_sudo:
            pw = self.prompt_sudo(f"{self.user} 的 sudo 密码: ")
            self.sudo_password = pw
        if pw is None:
            raise SSHError("需要 sudo 权限但未提供 sudo 密码（--sudo-password 或 DEPLOYKIT_SUDO_PASSWORD）")
        self._sudo_needs_password = True
        return True

    def _wrap(self, cmd: str, sudo: bool):
        if not sudo or self.is_root:
            return cmd, None
        needs_pw = self.ensure_sudo()
        if not needs_pw:
            return f"sudo -n bash -c {shlex.quote(cmd)}", None
        return f"sudo -S -p '' bash -c {shlex.quote(cmd)}", self.sudo_password

    # ------------------------------------------------------------------ 对外 API
    def run(
        self,
        cmd: str,
        sudo: bool = False,
        check: bool = True,
        quiet: bool = False,
        timeout: int = 1800,
    ) -> CommandResult:
        full, stdin_data = self._wrap(cmd, sudo)
        rc, out = self._exec(full, stdin_data, timeout=timeout, quiet=quiet)
        if check and rc != 0:
            tail = "\n".join(out.strip().splitlines()[-8:])
            raise SSHError(f"命令执行失败 (rc={rc}): {cmd.strip()[:120]}\n{tail}")
        return CommandResult(rc, out)

    def run_script(
        self,
        script: str,
        sudo: bool = False,
        check: bool = True,
        quiet: bool = False,
        timeout: int = 3600,
    ) -> CommandResult:
        """执行多行 bash 脚本。非 sudo 走 base64 管道；sudo 走临时文件（避免 stdin 冲突）。"""
        need_sudo = sudo and not self.is_root
        if need_sudo:
            self.ensure_sudo()
            tmp = f"/tmp/deploykit_{uuid.uuid4().hex[:10]}.sh"
            self._put_raw(tmp, script, mode=0o600)
            try:
                return self.run(f"bash {shlex.quote(tmp)}", sudo=True, check=check, quiet=quiet, timeout=timeout)
            finally:
                self._exec(f"rm -f {shlex.quote(tmp)}", quiet=True)
        b64 = base64.b64encode(script.encode("utf-8")).decode("ascii")
        return self.run(f"echo {b64} | base64 -d | bash -s", sudo=False, check=check, quiet=quiet, timeout=timeout)

    def _put_raw(self, remote_path: str, content: str, mode: int = 0o600) -> None:
        """通过 SFTP 写远端临时文件：创建后先 chmod 为私有权限（默认 0600），再写入内容。"""
        sftp = self._client.open_sftp()
        try:
            with sftp.open(remote_path, "w") as f:
                try:
                    sftp.chmod(remote_path, mode)
                except OSError:
                    pass
                f.write(content)
        finally:
            sftp.close()

    def read_file(self, path: str, sudo: bool = False) -> Optional[str]:
        res = self.run(f"cat {shlex.quote(path)}", sudo=sudo, check=False, quiet=True, timeout=60)
        return res.out if res.rc == 0 else None

    def write_file(self, path: str, content: str, mode: str = "0644", sudo: bool = False) -> None:
        tmp = f"/tmp/deploykit_{uuid.uuid4().hex[:10]}"
        self._put_raw(tmp, content, mode=0o600)
        try:
            if sudo and not self.is_root:
                self.run(
                    f"install -D -m {mode} {shlex.quote(tmp)} {shlex.quote(path)}",
                    sudo=True,
                    quiet=True,
                    timeout=60,
                )
            else:
                parent = posixpath.dirname(path) or "."
                self.run(
                    f"mkdir -p {shlex.quote(parent)} && install -m {mode} {shlex.quote(tmp)} {shlex.quote(path)}",
                    quiet=True,
                    timeout=60,
                )
        finally:
            self._exec(f"rm -f {shlex.quote(tmp)}", quiet=True)

    def exists(self, path: str, sudo: bool = False) -> bool:
        return self.run(f"test -e {shlex.quote(path)}", sudo=sudo, check=False, quiet=True, timeout=30).rc == 0

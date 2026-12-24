"""Docker 容器管理测试：参数校验、配置还原、部署/升级/替换/回滚与 CLI/GUI 集成。"""

import json
import os
import sys
import time
import unittest
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit import cli
from deploykit.containers import (
    build_run_args,
    container_action,
    container_logs,
    deploy_container,
    extract_container_spec,
    list_containers,
    list_images,
    merge_env,
    normalize_image,
    parse_env_entries,
    parse_ports_spec,
    parse_volumes_spec,
    replace_container,
    upgrade_container,
    validate_deploy_spec,
)
from deploykit.deployers import DeployContext, DeployError
from deploykit.gui_server import AppState
from deploykit.ssh import CommandResult, SSHError
from deploykit.system import SystemInfo
from tests.test_parsers import FakeSSH

SYSTEM = SystemInfo("h", "Ubuntu 22.04", "ubuntu", "22.04", "debian", "apt", "systemd", "x86_64", "5.15")


class CtrSSH:
    """按命令内容返回预设结果的 SSH 替身，并记录全部命令。"""

    user = "root"
    is_root = True

    def __init__(self, handler):
        self.handler = handler
        self.commands = []

    def run(self, cmd, sudo=False, check=True, quiet=False, timeout=1800):
        self.commands.append(cmd)
        res = self.handler(cmd)
        if res is None:
            res = CommandResult(0, "")
        elif isinstance(res, str):
            res = CommandResult(0, res)
        if isinstance(res, Exception):
            raise res
        if check and res.rc != 0:
            raise SSHError(f"命令执行失败 (rc={res.rc}): {cmd}\n{res.out}")
        return res


def make_ctx(ssh, options=None, logs=None):
    return DeployContext(ssh=ssh, system=SYSTEM, options=options or {}, log=(logs.append if logs is not None else (lambda *_: None)))


def sample_cfg(running=True):
    return [
        {
            "Id": "container-old-id",
            "Name": "/web",
            "Image": "sha256:oldid",
            "State": {"Running": running, "Status": "running" if running else "exited"},
            "Config": {
                "Image": "nginx:1.27",
                "Env": ["PATH=/usr/bin", "FOO=bar"],
                "Cmd": ["nginx", "-g", "daemon off;"],
                "Labels": {"app": "web"},
                "WorkingDir": "/app",
                "User": "",
                "Tty": False,
                "OpenStdin": False,
            },
            "HostConfig": {
                "PortBindings": {"80/tcp": [{"HostIp": "0.0.0.0", "HostPort": "8080"}]},
                "RestartPolicy": {"Name": "unless-stopped", "MaximumRetryCount": 0},
                "NetworkMode": "bridge",
                "Privileged": False,
            },
            "Mounts": [
                {"Type": "bind", "Source": "/data/html", "Destination": "/usr/share/nginx/html", "RW": True},
                {"Type": "volume", "Name": "web-data", "Source": "/var/lib/docker/volumes/web-data/_data", "Destination": "/data", "RW": False},
            ],
            "NetworkSettings": {"Networks": {"bridge": {}}},
        }
    ]


class TestValidation(unittest.TestCase):
    def test_parse_ports(self):
        self.assertEqual(parse_ports_spec("80:80, 127.0.0.1:8080:80, 53:53/udp"), ["80:80", "127.0.0.1:8080:80", "53:53/udp"])
        self.assertEqual(parse_ports_spec(["8080:80"]), ["8080:80"])
        for bad in ("abc", "99999:80", "80:0", "1.2.3.999:80:80", "80:80/sctp"):
            with self.assertRaises(ValueError, msg=bad):
                parse_ports_spec(bad)

    def test_parse_volumes(self):
        self.assertEqual(parse_volumes_spec("/data:/app, vol:/var/lib/data:ro"), ["/data:/app", "vol:/var/lib/data:ro"])
        for bad in ("/data", ":/app", "/data:", "/data:/app:bad", "/a b:/app"):
            with self.assertRaises(ValueError, msg=bad):
                parse_volumes_spec(bad)

    def test_parse_env_and_merge(self):
        self.assertEqual(parse_env_entries("A=1\nB=x=y\n"), ["A=1", "B=x=y"])
        with self.assertRaises(ValueError):
            parse_env_entries("NO_EQUALS")
        self.assertEqual(merge_env(["A=1", "B=2"], ["B=3", "C=4"]), ["A=1", "B=3", "C=4"])

    def test_normalize_image(self):
        self.assertEqual(normalize_image("nginx:1.27", "1.28"), "nginx:1.28")
        self.assertEqual(normalize_image("nginx", "1.28"), "nginx:1.28")
        self.assertEqual(normalize_image("registry:5000/app", "2"), "registry:5000/app:2")
        self.assertEqual(normalize_image("registry:5000/app:1", "2"), "registry:5000/app:2")
        with self.assertRaises(ValueError):
            normalize_image("nginx@sha256:abc", "1.28")

    def test_validate_deploy_spec(self):
        spec = validate_deploy_spec(
            {"name": "web", "image": "nginx:1.27", "ports": "80:80", "volumes": "/a:/b", "env": "A=1", "restart": "always", "command": "nginx -g 'daemon off;'"}
        )
        self.assertEqual(spec["name"], "web")
        self.assertEqual(spec["command"], ["nginx", "-g", "daemon off;"])
        for bad in (
            {"name": "", "image": "nginx"},
            {"name": "bad name", "image": "nginx"},
            {"name": "-bad", "image": "nginx"},
            {"name": "web", "image": ""},
            {"name": "web", "image": "--help"},
            {"name": "web", "image": "nginx", "restart": "sometimes"},
        ):
            with self.assertRaises(ValueError, msg=bad):
                validate_deploy_spec(bad)


class TestContainerOps(unittest.TestCase):
    def test_list_containers(self):
        out = (
            json.dumps({"ID": "abc", "Names": "web", "Image": "nginx:1.27", "State": "running", "Status": "Up 2 hours", "Ports": "0.0.0.0:8080->80/tcp"})
            + "\n"
            + json.dumps({"ID": "def", "Names": "db", "Image": "mysql:8.4", "State": "exited", "Status": "Exited (0) 1h ago", "Ports": ""})
            + "\n"
        )
        ssh = CtrSSH(lambda cmd: out)
        items = list_containers(make_ctx(ssh))
        self.assertEqual([c["name"] for c in items], ["web", "db"])
        self.assertEqual(items[0]["state"], "running")
        self.assertIn("--no-trunc", ssh.commands[0])

    def test_list_images(self):
        out = json.dumps({"Repository": "nginx", "Tag": "1.27", "ID": "abc123", "Size": "188MB", "CreatedSince": "2 weeks ago"}) + "\n"
        items = list_images(make_ctx(CtrSSH(lambda cmd: out)))
        self.assertEqual(items[0]["repository"], "nginx")
        self.assertEqual(items[0]["tag"], "1.27")

    def test_deploy_container(self):
        logs = []
        ssh = CtrSSH(lambda cmd: "abc123def456\n" if cmd.startswith("docker run") else "")
        res = deploy_container(
            make_ctx(ssh, logs=logs),
            {
                "name": "web",
                "image": "nginx:1.27",
                "ports": "8080:80",
                "volumes": "/data:/app",
                "env": "TZ=Asia/Shanghai\nA=1",
                "restart": "unless-stopped",
                "network": "mynet",
            },
        )
        self.assertEqual(res["name"], "web")
        self.assertEqual(res["id"], "abc123def456")
        self.assertTrue(any("docker pull nginx:1.27" in c for c in ssh.commands))
        run_cmd = next(c for c in ssh.commands if c.startswith("docker run"))
        for token in ("--name web", "-p 8080:80", "-v /data:/app", "-e TZ=Asia/Shanghai", "-e A=1", "--restart unless-stopped", "--network mynet", "nginx:1.27"):
            self.assertIn(token, run_cmd)

    def test_deploy_duplicate_name_rejected(self):
        ssh = CtrSSH(lambda cmd: "web\n" if "ps -a --filter" in cmd else "")
        with self.assertRaises(DeployError) as cm:
            deploy_container(make_ctx(ssh), {"name": "web", "image": "nginx:1.27"})
        self.assertIn("容器已存在", str(cm.exception))
        self.assertFalse(any(c.startswith("docker run") for c in ssh.commands))

    def test_extract_spec(self):
        spec = extract_container_spec(sample_cfg()[0])
        self.assertEqual(spec["image"], "nginx:1.27")
        self.assertIn("0.0.0.0:8080:80/tcp", spec["ports"])
        self.assertEqual(spec["volumes"], ["/data/html:/usr/share/nginx/html", "web-data:/data:ro"])
        self.assertEqual(spec["restart"], "unless-stopped")
        self.assertEqual(spec["network"], "bridge")
        self.assertEqual(spec["labels"], {"app": "web"})
        self.assertEqual(spec["command"], ["nginx", "-g", "daemon off;"])
        self.assertEqual(spec["workdir"], "/app")

    def test_build_run_args_skips_ports_for_host_network(self):
        args = build_run_args("web", "nginx:1.27", ports=["80:80"], network="host")
        self.assertNotIn("-p", args)
        self.assertIn("--network", args)

    def test_upgrade_changed(self):
        cfg = json.dumps(sample_cfg())

        def handler(cmd):
            if "docker inspect -f" in cmd:
                if ".State.Running" in cmd:
                    return "true\n"
                if ".Image" in cmd:
                    return "sha256:newid\n"
            if cmd.startswith("docker image inspect"):
                return "sha256:newid\n"
            if cmd.startswith("docker inspect web"):
                return cfg
            if cmd.startswith("docker pull"):
                return "Pulled\n"
            if cmd.startswith("docker run"):
                return "newcid123456\n"
            return ""

        ssh = CtrSSH(handler)
        res = upgrade_container(make_ctx(ssh), "web", tag="1.28")
        self.assertTrue(res["changed"])
        self.assertEqual(res["new_image"], "nginx:1.28")
        self.assertEqual(res["old_id"], "sha256:oldid")
        self.assertEqual(res["new_id"], "sha256:newid")
        cmds = ssh.commands
        i_stop = next(i for i, c in enumerate(cmds) if c.startswith("docker stop web"))
        i_rename = next(i for i, c in enumerate(cmds) if c.startswith("docker rename web "))
        i_run = next(i for i, c in enumerate(cmds) if c.startswith("docker run"))
        self.assertLess(i_stop, i_rename)
        self.assertLess(i_rename, i_run)
        run_cmd = cmds[i_run]
        for token in ("--name web", "-p 0.0.0.0:8080:80/tcp", "-v /data/html:/usr/share/nginx/html", "-v web-data:/data:ro", "-e FOO=bar", "--restart unless-stopped", "--label app=web", "nginx:1.28"):
            self.assertIn(token, run_cmd)
        backup = cmds[i_rename].split()[-1]
        self.assertTrue(any(c == f"docker rm -f {backup}" for c in cmds))

    def test_upgrade_no_change(self):
        cfg = json.dumps(sample_cfg())
        ssh = CtrSSH(
            lambda cmd: cfg
            if cmd.startswith("docker inspect web")
            else ("sha256:oldid\n" if cmd.startswith("docker image inspect") else "")
        )
        res = upgrade_container(make_ctx(ssh), "web")
        self.assertFalse(res["changed"])
        self.assertFalse(any(c.startswith(("docker stop", "docker rename", "docker run")) for c in ssh.commands))

    def test_upgrade_force_recreates_when_unchanged(self):
        cfg = json.dumps(sample_cfg())
        ssh = CtrSSH(
            lambda cmd: cfg
            if cmd.startswith("docker inspect web")
            else ("sha256:oldid\n" if cmd.startswith("docker image inspect") else ("true\n" if ".State.Running" in cmd else ""))
        )
        res = upgrade_container(make_ctx(ssh), "web", force=True)
        self.assertTrue(res["changed"])
        self.assertTrue(any(c.startswith("docker run") for c in ssh.commands))

    def test_upgrade_rollback_on_run_failure(self):
        cfg = json.dumps(sample_cfg())
        ssh = CtrSSH(
            lambda cmd: cfg
            if cmd.startswith("docker inspect web")
            else (
                "sha256:newid\n"
                if cmd.startswith("docker image inspect")
                else (CommandResult(1, "Error: port 8080 already allocated") if cmd.startswith("docker run") else "")
            )
        )
        with self.assertRaises(DeployError) as cm:
            upgrade_container(make_ctx(ssh), "web", tag="1.28")
        self.assertIn("已回滚", str(cm.exception))
        rename_cmd = next(c for c in ssh.commands if c.startswith("docker rename web "))
        backup = rename_cmd.split()[-1]
        self.assertIn(f"docker rename {backup} web", ssh.commands)
        self.assertIn("docker start web", ssh.commands)
        self.assertIn("docker rm -f web", ssh.commands)

    def test_upgrade_stopped_container_skips_stop_and_running_check(self):
        cfg = json.dumps(sample_cfg(running=False))
        ssh = CtrSSH(
            lambda cmd: cfg
            if cmd.startswith("docker inspect web")
            else ("sha256:newid\n" if cmd.startswith("docker image inspect") else ("newcid\n" if cmd.startswith("docker run") else ""))
        )
        res = upgrade_container(make_ctx(ssh), "web", tag="1.28")
        self.assertTrue(res["changed"])
        self.assertFalse(any(c.startswith("docker stop") for c in ssh.commands))
        self.assertFalse(any(".State.Running" in c for c in ssh.commands))
        self.assertTrue(any(c.startswith("docker run") for c in ssh.commands))

    def test_replace_with_new_image_and_env(self):
        cfg = json.dumps(sample_cfg())
        ssh = CtrSSH(
            lambda cmd: cfg
            if cmd.startswith("docker inspect web")
            else ("true\n" if ".State.Running" in cmd else ("newcid\n" if cmd.startswith("docker run") else ""))
        )
        res = replace_container(make_ctx(ssh), "web", image="nginx", tag="1.29", env=["FOO=new", "BAR=1"])
        self.assertEqual(res["new_image"], "nginx:1.29")
        self.assertTrue(any(c == "docker pull nginx:1.29" for c in ssh.commands))
        run_cmd = next(c for c in ssh.commands if c.startswith("docker run"))
        for token in ("nginx:1.29", "-e FOO=new", "-e BAR=1", "-e PATH=/usr/bin", "-p 0.0.0.0:8080:80/tcp", "-v /data/html:/usr/share/nginx/html"):
            self.assertIn(token, run_cmd)

    def test_replace_same_image_does_not_pull(self):
        cfg = json.dumps(sample_cfg())
        ssh = CtrSSH(
            lambda cmd: cfg
            if cmd.startswith("docker inspect web")
            else ("true\n" if ".State.Running" in cmd else ("newcid\n" if cmd.startswith("docker run") else ""))
        )
        replace_container(make_ctx(ssh), "web")
        self.assertFalse(any(c.startswith("docker pull") for c in ssh.commands))
        self.assertTrue(any(c.startswith("docker run") for c in ssh.commands))

    def test_actions_and_logs(self):
        ssh = CtrSSH(lambda cmd: "log line 1\nlog line 2\n" if "logs" in cmd else "ok\n")
        ctx = make_ctx(ssh)
        container_action(ctx, "web", "stop")
        container_action(ctx, "web", "start")
        container_action(ctx, "web", "restart")
        container_action(ctx, "web", "rm")
        self.assertIn("docker stop web", ssh.commands)
        self.assertIn("docker start web", ssh.commands)
        self.assertIn("docker restart web", ssh.commands)
        self.assertIn("docker rm -f web", ssh.commands)
        self.assertEqual(container_logs(ctx, "web", 50), "log line 1\nlog line 2\n")
        self.assertTrue(any("--tail 50 web" in c for c in ssh.commands))
        with self.assertRaises(ValueError):
            container_action(ctx, "web", "killall")

    def test_action_failure_raises(self):
        ssh = CtrSSH(lambda cmd: CommandResult(1, "No such container: nope"))
        with self.assertRaises(DeployError) as cm:
            container_action(make_ctx(ssh), "nope", "start")
        self.assertIn("No such container", str(cm.exception))


class TestCliAndGui(unittest.TestCase):
    def test_cli_parser_containers(self):
        parser = cli.build_parser()
        a = parser.parse_args(["containers", "-H", "1.2.3.4", "list"])
        self.assertEqual((a.command, a.action), ("containers", "list"))
        a = parser.parse_args(["docker", "-H", "1.2.3.4", "upgrade", "web", "--image", "nginx:1.28", "--force"])
        self.assertEqual(a.action, "upgrade")
        self.assertEqual(a.name, "web")
        self.assertEqual(a.image, "nginx:1.28")
        self.assertTrue(a.force)
        a = parser.parse_args(["containers", "-H", "1.2.3.4", "deploy", "web", "--image", "nginx:1.27", "--env", "A=1", "--env", "B=2", "--ports", "80:80"])
        self.assertEqual(a.env, ["A=1", "B=2"])
        self.assertEqual(a.name, "web")

    def test_gui_snapshot_has_container_fields(self):
        snap = AppState().snapshot(0)
        for key in ("containers", "containers_error", "container_logs", "docker_installed"):
            self.assertIn(key, snap)
        self.assertEqual(snap["containers"], [])
        self.assertFalse(snap["docker_installed"])

    def test_gui_fetch_container_logs(self):
        state = AppState()
        ssh = CtrSSH(lambda cmd: "hello log\n")
        state.ctx = DeployContext(ssh=ssh, system=SYSTEM, options={}, log=lambda *_: None)
        res = state.fetch_container_logs("web", 20)
        self.assertTrue(res["ok"])
        self.assertEqual(res["text"], "hello log\n")
        self.assertEqual(state.container_logs["name"], "web")
        bad = state.fetch_container_logs("bad name", 20)
        self.assertFalse(bad["ok"])

    def test_gui_start_container_deploy_job(self):
        state = AppState()
        ctx = DeployContext(ssh=FakeSSH({}), system=SYSTEM, options={}, log=lambda *_: None)
        state.ctx = ctx
        state.session = object()
        called = {}

        def fake_deploy(ctx_, spec):
            called["spec"] = spec
            return {"name": spec["name"], "image": spec["image"]}

        with patch("deploykit.gui_server.deploy_container", fake_deploy), patch.object(state, "refresh_containers", lambda: []):
            ok, _ = state.start_container_deploy({"name": "web", "image": "nginx:1.27"})
            self.assertTrue(ok)
            deadline = time.time() + 5
            while state._job_running() and time.time() < deadline:
                time.sleep(0.02)
        self.assertEqual(called["spec"]["name"], "web")

    def test_gui_start_container_refresh_job(self):
        state = AppState()
        state.ctx = DeployContext(ssh=FakeSSH({}), system=SYSTEM, options={}, log=lambda *_: None)
        state.session = object()
        with patch.object(state, "refresh_containers", lambda: [{"name": "web"}]):
            ok, _ = state.start_container_refresh()
            self.assertTrue(ok)
            deadline = time.time() + 5
            while state._job_running() and time.time() < deadline:
                time.sleep(0.02)
        self.assertIsNone(state.job["error"], state.job)
        self.assertEqual(state.job["result"], {"containers": [{"name": "web"}]})


if __name__ == "__main__":
    unittest.main(verbosity=2)

"""连接后环境盘点（inspect）与已安装跳过安装的测试。"""

import os
import sys
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit import cli
from deploykit.deployers import get_deployers, inspect_all
from deploykit.deployers.base import probe_service
from deploykit.deployers.docker import DockerDeployer
from deploykit.deployers.nginx import NginxDeployer
from deploykit.deployers.nodejs import NodeJsDeployer
from deploykit.deployers.redis import RedisDeployer
from deploykit.system import SystemInfo
from tests.test_parsers import FakeSSH, make_ctx

SYSTEM = SystemInfo("h", "Ubuntu 22.04", "ubuntu", "22.04", "debian", "apt", "systemd", "x86_64", "5.15")
SYSTEM_NOSYSTEMD = SystemInfo("h", "Alpine", "alpine", "3.19", "unknown", "unknown", "other", "x86_64", "6.6")


class TestProbeService(unittest.TestCase):
    def test_active(self):
        ssh = FakeSSH({"list-unit-files": "ACTIVE docker"})
        self.assertEqual(probe_service(ssh, ("docker",), SYSTEM), ("docker", True))

    def test_inactive(self):
        ssh = FakeSSH({"list-unit-files": "INACTIVE nginx"})
        self.assertEqual(probe_service(ssh, ("nginx",), SYSTEM), ("nginx", False))

    def test_none(self):
        ssh = FakeSSH({"list-unit-files": "NONE"})
        self.assertEqual(probe_service(ssh, ("mysql", "mysqld"), SYSTEM), (None, None))

    def test_no_units_or_non_systemd(self):
        ssh = FakeSSH({"list-unit-files": "ACTIVE docker"})
        self.assertEqual(probe_service(ssh, (), SYSTEM), (None, None))
        self.assertEqual(probe_service(ssh, ("docker",), SYSTEM_NOSYSTEMD), (None, None))
        self.assertEqual(ssh.commands, [])


class TestInspect(unittest.TestCase):
    def test_docker_installed_running(self):
        ssh = FakeSSH(
            {
                "docker --version": "Docker version 27.1.1, build 6312585",
                "list-unit-files": "ACTIVE docker",
            }
        )
        p = DockerDeployer().inspect(make_ctx(ssh))
        self.assertTrue(p["installed"])
        self.assertIn("Docker version 27.1.1", p["version"])
        self.assertTrue(p["running"])
        self.assertEqual(p["unit"], "docker")

    def test_nginx_installed_stopped(self):
        ssh = FakeSSH(
            {
                "nginx -v": "nginx version: nginx/1.24.0 (Ubuntu)",
                "list-unit-files": "INACTIVE nginx",
            }
        )
        p = NginxDeployer().inspect(make_ctx(ssh))
        self.assertTrue(p["installed"])
        self.assertFalse(p["running"])

    def test_redis_not_installed(self):
        ssh = FakeSSH({})
        p = RedisDeployer().inspect(make_ctx(ssh))
        self.assertFalse(p["installed"])
        self.assertIsNone(p["version"])
        self.assertIsNone(p["running"])
        # 未安装时不再探测服务
        self.assertFalse(any("list-unit-files" in c for c in ssh.commands))

    def test_node_no_service(self):
        ssh = FakeSSH({"node -v": "v22.1.0"})
        p = NodeJsDeployer().inspect(make_ctx(ssh))
        self.assertTrue(p["installed"])
        self.assertEqual(p["version"], "v22.1.0")
        self.assertIsNone(p["running"])
        self.assertIsNone(p["unit"])

    def test_detect_exception_marks_not_installed(self):
        class Boom(DockerDeployer):
            def detect(self, ctx):
                raise RuntimeError("boom")

        p = Boom().inspect(make_ctx(FakeSSH({})))
        self.assertFalse(p["installed"])
        self.assertIsNone(p["version"])

    def test_inspect_all_order_and_shape(self):
        ssh = FakeSSH({"node -v": "v22.1.0", "python3 --version": "Python 3.12.3"})
        probes = inspect_all(make_ctx(ssh))
        ids = [p["id"] for p in probes]
        self.assertEqual(ids, [d.id for d in get_deployers()])
        self.assertEqual(len(probes), 7)
        for p in probes:
            self.assertEqual(set(p.keys()), {"id", "name", "installed", "version", "unit", "running"})
        by_id = {p["id"]: p for p in probes}
        self.assertTrue(by_id["nodejs"]["installed"])
        self.assertTrue(by_id["python"]["installed"])
        self.assertFalse(by_id["docker"]["installed"])

    def test_probe_label_text(self):
        running = {"installed": True, "version": "Docker version 27.1.1", "running": True}
        stopped = {"installed": True, "version": "nginx/1.24.0", "running": False}
        nosvc = {"installed": True, "version": "v22.1.0", "running": None}
        missing = {"installed": False, "version": None, "running": None}
        self.assertIn("已安装 · 运行中", cli._probe_label(running))
        self.assertIn("已安装 · 未启动", cli._probe_label(stopped))
        self.assertIn("已安装", cli._probe_label(nosvc))
        self.assertIn("未安装", cli._probe_label(missing))


class TestSkipReinstall(unittest.TestCase):
    def test_nginx_installed_skips_package_install(self):
        ssh = FakeSSH(
            {
                "nginx -v": "nginx version: nginx/1.24.0",
                "nginx -t": "nginx: configuration file /etc/nginx/nginx.conf test is successful",
            }
        )
        ctx = make_ctx(ssh)
        NginxDeployer().deploy(ctx)
        joined = "\n".join(ssh.commands)
        self.assertNotIn("apt-get", joined)
        self.assertNotIn("dnf", joined)
        # 仍然确保服务启动并校验配置
        self.assertTrue(any("systemctl enable --now nginx" in c for c in ssh.commands))
        self.assertTrue(any("nginx -t" in c for c in ssh.commands))

    def test_docker_installed_skips_official_script(self):
        class FakeSSHWithWrite(FakeSSH):
            def __init__(self, responses):
                super().__init__(responses)
                self.files = {}

            def read_file(self, path, sudo=False):
                return self.files.get(path)

            def write_file(self, path, content, mode="0644", sudo=False):
                self.files[path] = content

        ssh = FakeSSHWithWrite(
            {
                "docker --version": "Docker version 27.1.1, build 6312585",
                "docker info": "",
                "docker compose version": "Docker Compose version v2.29.1",
            }
        )
        ctx = make_ctx(ssh)
        DockerDeployer().deploy(ctx)
        joined = "\n".join(ssh.commands)
        self.assertNotIn("get.docker.com", joined)
        self.assertNotIn("apt-get", joined)
        # 已有 daemon.json 时不覆盖
        ssh.files["/etc/docker/daemon.json"] = '{"existing": true}'
        DockerDeployer().deploy(ctx)
        self.assertEqual(ssh.files["/etc/docker/daemon.json"], '{"existing": true}')


if __name__ == "__main__":
    unittest.main(verbosity=2)

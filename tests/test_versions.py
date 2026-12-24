"""环境版本可选功能的测试：选项声明、各部署器版本化安装脚本、CLI 参数与 GUI 状态。"""

import io
import os
import sys
import time
import unittest
from contextlib import redirect_stdout
from unittest.mock import patch

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit import cli
from deploykit.deployers import DeployContext, get_deployer, get_deployers
from deploykit.deployers.docker import DockerDeployer
from deploykit.deployers.mysql import MysqlDeployer
from deploykit.deployers.nginx import NginxDeployer
from deploykit.deployers.nodejs import NodeJsDeployer
from deploykit.deployers.python_env import PythonDeployer
from deploykit.gui_server import AppState
from deploykit.ssh import CommandResult, SSHError
from deploykit.system import SystemInfo
from tests.test_parsers import FakeSSH, make_ctx

SYSTEM = SystemInfo("h", "Ubuntu 22.04", "ubuntu", "22.04", "debian", "apt", "systemd", "x86_64", "5.15")
SYSTEM_CENTOS = SystemInfo("h", "CentOS 9", "centos", "9", "rhel", "dnf", "systemd", "x86_64", "5.14")


class ScriptSSH(FakeSSH):
    """记录 run_script 调用，并可模拟文件读写与脚本失败。"""

    def __init__(self, responses=None, on_script=None):
        super().__init__(responses)
        self.scripts = []
        self.files = {}
        self.on_script = on_script

    def run_script(self, script, sudo=False, timeout=1800, **kw):
        self.scripts.append(script)
        if self.on_script:
            res = self.on_script(script)
            if isinstance(res, CommandResult):
                return res
            if isinstance(res, Exception):
                raise res
        return CommandResult(0, "")

    def read_file(self, path, sudo=False):
        return self.files.get(path)

    def write_file(self, path, content, mode="0644", sudo=False):
        self.files[path] = content


class TestVersionOptions(unittest.TestCase):
    def test_versioned_deployers_declare_options(self):
        for did in ("docker", "nodejs", "nginx", "mysql", "python"):
            d = get_deployer(did)
            self.assertTrue(d.version_options, did)
            self.assertTrue(all(v and label for v, label in d.version_options), did)

    def test_non_versioned_deployers(self):
        for did in ("redis", "fail2ban"):
            d = get_deployer(did)
            self.assertEqual(d.version_options, ())
            self.assertEqual(d.version_choices(), [{"value": "", "label": d.default_label}])

    def test_version_choices_and_default(self):
        node = get_deployer("nodejs")
        self.assertEqual(node.default_version, "24")
        values = [c["value"] for c in node.version_choices()]
        self.assertEqual(values, ["18", "20", "22", "24"])  # 默认值在选项中，不重复补“默认”
        docker = get_deployer("docker")
        choices = docker.version_choices()
        self.assertEqual(choices[0]["value"], "")
        self.assertIn("最新", choices[0]["label"])
        self.assertEqual([c["value"] for c in choices[1:]], ["26", "27", "28", "29"])
        self.assertEqual(docker.version_choices()[0]["value"], "")

    def test_selected_version_and_validity(self):
        d = DockerDeployer()
        self.assertEqual(d.selected_version(make_ctx(FakeSSH({}), {"docker_version": "27"})), "27")
        self.assertEqual(d.selected_version(make_ctx(FakeSSH({}))), "")
        self.assertTrue(d.is_valid_version("27"))
        self.assertTrue(d.is_valid_version(""))
        self.assertFalse(d.is_valid_version("99"))


class TestDockerVersions(unittest.TestCase):
    def test_pinned_version_passed_to_script(self):
        ssh = ScriptSSH({})
        DockerDeployer().deploy(make_ctx(ssh, {"docker_version": "27"}))
        self.assertTrue(ssh.scripts)
        self.assertIn("--version 27", ssh.scripts[0])

    def test_pinned_version_with_cn_mirror(self):
        ssh = ScriptSSH({})
        DockerDeployer().deploy(make_ctx(ssh, {"docker_version": "29", "mirror": "cn"}))
        self.assertIn("--version 29 --mirror Aliyun", ssh.scripts[0])

    def test_default_version_has_no_version_flag(self):
        ssh = ScriptSSH({})
        DockerDeployer().deploy(make_ctx(ssh, {}))
        self.assertNotIn("--version", ssh.scripts[0])

    def test_pinned_failure_falls_back_to_latest(self):
        def on_script(script):
            if "--version" in script:
                return SSHError("version not found")
            return CommandResult(0, "")

        ssh = ScriptSSH({}, on_script=on_script)
        DockerDeployer().deploy(make_ctx(ssh, {"docker_version": "27"}))
        self.assertEqual(len(ssh.scripts), 2)
        self.assertIn("--version 27", ssh.scripts[0])
        self.assertNotIn("--version", ssh.scripts[1])


class TestNodeVersions(unittest.TestCase):
    def test_nodejs_version_selects_nodesource_major(self):
        ssh = ScriptSSH({})
        ssh.responses["node -v"] = lambda cmd: "v22.1.0" if ssh.scripts else CommandResult(1, "")
        NodeJsDeployer().deploy(make_ctx(ssh, {"nodejs_version": "22"}))
        self.assertIn("deb.nodesource.com/setup_22.x", ssh.scripts[0])

    def test_node_major_legacy_option_still_works(self):
        ssh = ScriptSSH({})
        ssh.responses["node -v"] = lambda cmd: "v20.1.0" if ssh.scripts else CommandResult(1, "")
        NodeJsDeployer().deploy(make_ctx(ssh, {"node_major": "20"}))
        self.assertIn("setup_20.x", ssh.scripts[0])

    def test_nodejs_version_takes_precedence(self):
        ssh = ScriptSSH({})
        ssh.responses["node -v"] = lambda cmd: "v22.1.0" if ssh.scripts else CommandResult(1, "")
        NodeJsDeployer().deploy(make_ctx(ssh, {"node_major": "20", "nodejs_version": "22"}))
        self.assertIn("setup_22.x", ssh.scripts[0])


class TestNginxVersions(unittest.TestCase):
    def test_mainline_repo(self):
        ssh = ScriptSSH({"VERSION_CODENAME": "noble\n"})
        NginxDeployer().deploy(make_ctx(ssh, {"nginx_version": "mainline"}))
        joined = "\n".join(ssh.scripts)
        self.assertIn("nginx.org/packages/mainline/ubuntu noble nginx", joined)
        self.assertIn("nginx_signing.key", joined)

    def test_stable_repo(self):
        ssh = ScriptSSH({"VERSION_CODENAME": "bookworm\n"})
        ctx = DeployContext(ssh, SystemInfo("h", "Debian 12", "debian", "12", "debian", "apt", "systemd", "x86_64", "6.1"), {"nginx_version": "stable"}, log=lambda *_: None)
        NginxDeployer().deploy(ctx)
        joined = "\n".join(ssh.scripts)
        self.assertIn("nginx.org/packages/debian bookworm nginx", joined)

    def test_official_failure_falls_back_to_distro(self):
        def on_script(script):
            if "nginx.org" in script:
                return SSHError("repo unavailable")
            return CommandResult(0, "")

        ssh = ScriptSSH({"VERSION_CODENAME": "noble\n"}, on_script=on_script)
        NginxDeployer().deploy(make_ctx(ssh, {"nginx_version": "stable"}))
        self.assertIn("nginx.org", ssh.scripts[0])
        self.assertTrue(any("apt-get install" in s and "nginx" in s for s in ssh.scripts[1:]))
        self.assertTrue(any("rm -f /etc/apt/sources.list.d/nginx.list" in c for c in ssh.commands))


class TestMysqlVersions(unittest.TestCase):
    def test_mysql_84_lts_repo_and_password(self):
        logs = []
        ssh = ScriptSSH(
            {"VERSION_CODENAME": "jammy\n"},
            on_script=lambda s: CommandResult(0, "DEPLOYKIT_MYSQL_ROOT_PASSWORD=abc123def456\n"),
        )
        ctx = DeployContext(ssh, SYSTEM, {"mysql_version": "8.4"}, log=logs.append)
        MysqlDeployer().deploy(ctx)
        script = ssh.scripts[0]
        self.assertIn("repo.mysql.com/apt/ubuntu jammy mysql-8.4-lts", script)
        self.assertIn("debconf-set-selections", script)
        self.assertTrue(any("abc123def456" in l for l in logs))

    def test_mysql_80_and_97_components(self):
        for ver, comp in (("8.0", "mysql-8.0"), ("9.7", "mysql-9.7-lts")):
            ssh = ScriptSSH({"VERSION_CODENAME": "noble\n"})
            MysqlDeployer().deploy(make_ctx(ssh, {"mysql_version": ver}))
            self.assertIn(f"noble {comp}", ssh.scripts[0])

    def test_mysql_version_on_rpm_falls_back_to_distro(self):
        logs = []
        ssh = ScriptSSH({})
        ctx = DeployContext(ssh, SYSTEM_CENTOS, {"mysql_version": "8.4"}, log=logs.append)
        MysqlDeployer().deploy(ctx)
        self.assertTrue(any("仅支持 apt 系" in l for l in logs))
        self.assertIn("dnf install", ssh.scripts[0])


class TestPythonVersions(unittest.TestCase):
    def test_deadsnakes_install(self):
        state = {"installed": False}
        logs = []

        def on_script(script):
            state["installed"] = True
            return CommandResult(0, "")

        ssh = ScriptSSH({}, on_script=on_script)
        orig_run = ssh.run

        def run(cmd, **kw):
            if "command -v python3.12" in cmd:
                ssh.commands.append(cmd)
                return CommandResult(0 if state["installed"] else 1, "")
            return orig_run(cmd, **kw)

        ssh.run = run
        ctx = DeployContext(ssh, SYSTEM, {"python_version": "3.12"}, log=logs.append)
        PythonDeployer().deploy(ctx)
        joined = "\n".join(ssh.scripts)
        self.assertIn("ppa:deadsnakes/ppa", joined)
        self.assertIn("python3.12-venv", joined)
        self.assertTrue(any("Python 3.12 就绪" in l for l in logs))

    def test_non_ubuntu_falls_back(self):
        logs = []
        ssh = ScriptSSH({})
        orig_run = ssh.run

        def run(cmd, **kw):
            if "command -v python3.12" in cmd:
                ssh.commands.append(cmd)
                return CommandResult(1, "")
            return orig_run(cmd, **kw)

        ssh.run = run
        ctx = DeployContext(ssh, SYSTEM_CENTOS, {"python_version": "3.12"}, log=logs.append)
        PythonDeployer().deploy(ctx)
        self.assertTrue(any("deadsnakes PPA" in l for l in logs))
        self.assertEqual(ssh.scripts, [])  # 系统已有 python3/pip3（FakeSSH 默认成功），无需安装


class TestCliVersions(unittest.TestCase):
    def test_parse_versions(self):
        self.assertEqual(
            cli._parse_versions("docker=27, nodejs=22，nginx=stable"),
            {"docker": "27", "nodejs": "22", "nginx": "stable"},
        )
        self.assertEqual(cli._parse_versions(""), {})
        with self.assertRaises(ValueError):
            cli._parse_versions("docker27")

    def test_validate_versions(self):
        self.assertIsNone(cli._validate_versions({"docker": "27", "nodejs": "22", "nginx": "stable"}))
        self.assertIsNone(cli._validate_versions({"docker": ""}))
        self.assertIn("不支持的版本", cli._validate_versions({"docker": "99"}))
        self.assertIn("不支持指定版本", cli._validate_versions({"redis": "7"}))
        self.assertIn("未知部署项", cli._validate_versions({"nope": "1"}))

    def test_ask_versions(self):
        ctx = make_ctx(FakeSSH({}), {})
        with patch("builtins.input", side_effect=["3"]), redirect_stdout(io.StringIO()):
            cli._ask_versions(ctx, ["docker"])
        # docker 选项顺序: [1] 默认 [2] 26 [3] 27 ...
        self.assertEqual(ctx.options["docker_version"], "27")

    def test_ask_versions_default_on_empty_input(self):
        ctx = make_ctx(FakeSSH({}), {})
        with patch("builtins.input", return_value=""), redirect_stdout(io.StringIO()):
            cli._ask_versions(ctx, ["nodejs"])
        self.assertEqual(ctx.options["nodejs_version"], "24")

    def test_run_rejects_invalid_version_before_connecting(self):
        parser = cli.build_parser()
        args = parser.parse_args(["run", "-H", "203.0.113.1", "-e", "docker", "--versions", "docker=99"])
        with redirect_stdout(io.StringIO()) as out:
            rc = cli._cmd_run(args)
        self.assertEqual(rc, 1)
        self.assertIn("不支持的版本", out.getvalue())

    def test_list_shows_version_choices(self):
        with redirect_stdout(io.StringIO()) as out:
            cli._cmd_list()
        text = out.getvalue()
        self.assertIn("可选版本", text)
        self.assertIn("stable", text)


class TestGuiVersions(unittest.TestCase):
    def test_snapshot_includes_versions(self):
        state = AppState()
        snap = state.snapshot(0)
        by_id = {d["id"]: d for d in snap["deployers"]}
        self.assertEqual(by_id["nodejs"]["default_version"], "24")
        self.assertEqual([v["value"] for v in by_id["nodejs"]["versions"]], ["18", "20", "22", "24"])
        self.assertEqual(by_id["docker"]["versions"][0]["value"], "")
        self.assertEqual(by_id["redis"]["versions"], [{"value": "", "label": "默认（最新）"}])

    def test_start_deploy_passes_versions_into_options(self):
        state = AppState()
        ctx = DeployContext(FakeSSH({}), SYSTEM, options={}, log=lambda *_: None)
        state.ctx = ctx
        state.session = object()  # 仅用于通过“已连接”检查
        captured = {}

        def fake_run_deployers(ctx_, ids, notify=None):
            captured.update(ctx_.options)
            return []

        with patch("deploykit.gui_server.run_deployers", fake_run_deployers):
            ok, _ = state.start_deploy(["docker", "nodejs"], "cn", "24", {"docker": "27", "nodejs": "22"})
            self.assertTrue(ok)
            deadline = time.time() + 5
            while state._job_running() and time.time() < deadline:
                time.sleep(0.02)
        self.assertEqual(captured.get("docker_version"), "27")
        self.assertEqual(captured.get("nodejs_version"), "22")
        self.assertEqual(captured.get("node_major"), "22")
        self.assertEqual(captured.get("mirror"), "cn")

    def test_all_deployers_version_keys_consistent(self):
        for d in get_deployers():
            self.assertEqual(d.version_key, f"{d.id}_version")


if __name__ == "__main__":
    unittest.main(verbosity=2)

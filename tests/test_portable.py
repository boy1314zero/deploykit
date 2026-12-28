"""便携化（U 盘 / 换机 / 换盘符）相关逻辑测试。"""

import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from deploykit import cli, config


class TestPortableConfig(unittest.TestCase):
    def test_data_dir_follows_project_by_default(self):
        self.assertEqual(config.CONFIG_DIR, config.PROJECT_ROOT / "data")
        self.assertEqual(config.PROFILES_FILE, config.CONFIG_DIR / "profiles.json")
        self.assertEqual(config.PLUGIN_DIR, config.CONFIG_DIR / "plugins")
        self.assertEqual(config.KEYS_DIR, config.PROJECT_ROOT / "keys")

    def test_env_override(self):
        with tempfile.TemporaryDirectory() as tmp:
            env = dict(os.environ, DEPLOYKIT_HOME=tmp)
            out = subprocess.run(
                [
                    sys.executable,
                    "-c",
                    "import sys, os; sys.path.insert(0, os.getcwd()); "
                    "from deploykit.config import CONFIG_DIR, PROFILES_FILE; print(CONFIG_DIR); print(PROFILES_FILE)",
                ],
                cwd=str(config.PROJECT_ROOT),
                env=env,
                capture_output=True,
                text=True,
            )
            self.assertEqual(out.returncode, 0, out.stderr)
            lines = out.stdout.strip().splitlines()
            self.assertEqual(Path(lines[0]), Path(tmp).resolve())
            self.assertEqual(Path(lines[1]), Path(tmp).resolve() / "profiles.json")

    def test_key_path_relative_to_project(self):
        resolved = config.resolve_key_path("keys/id_ed25519")
        self.assertEqual(Path(resolved), config.PROJECT_ROOT / "keys" / "id_ed25519")
        self.assertTrue(os.path.isabs(resolved))

    def test_key_path_home_and_absolute(self):
        home = os.path.expanduser("~/.ssh/id_rsa")
        self.assertEqual(Path(config.resolve_key_path("~/.ssh/id_rsa")), Path(home))
        self.assertEqual(Path(config.resolve_key_path(home)), Path(home))
        self.assertEqual(config.resolve_key_path(""), "")

    def test_relativize_key_path(self):
        inside = str(config.PROJECT_ROOT / "keys" / "id_ed25519")
        self.assertEqual(config.relativize_key_path(inside), "keys/id_ed25519")
        self.assertEqual(config.relativize_key_path("keys/id_ed25519"), "keys/id_ed25519")
        outside = os.path.expanduser("~/.ssh/id_rsa")
        self.assertEqual(config.relativize_key_path(outside), outside)
        self.assertEqual(config.relativize_key_path(""), "")

    def test_save_and_load_in_project_data_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            with mock.patch.object(config, "CONFIG_DIR", tmp_path), mock.patch.object(
                config, "PROFILES_FILE", tmp_path / "profiles.json"
            ), mock.patch.object(config, "LEGACY_CONFIG_DIR", tmp_path / "legacy"):
                config.upsert_profile(config.Profile(name="prod", host="10.0.0.1", user="root", auth="key", key_path="keys/id_ed25519"))
                self.assertTrue((tmp_path / "profiles.json").exists())
                loaded = config.load_profiles()
                self.assertEqual(loaded["prod"].host, "10.0.0.1")
                self.assertEqual(loaded["prod"].key_path, "keys/id_ed25519")
                # 相对 key_path 能被解析到项目目录
                self.assertTrue(Path(config.resolve_key_path(loaded["prod"].key_path)).is_absolute())

    def test_legacy_home_profiles_fallback(self):
        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = Path(tmp)
            legacy = tmp_path / "legacy"
            legacy.mkdir()
            (legacy / "profiles.json").write_text(
                json.dumps({"profiles": [{"name": "old", "host": "1.2.3.4"}]}), encoding="utf-8"
            )
            with mock.patch.object(config, "CONFIG_DIR", tmp_path / "data"), mock.patch.object(
                config, "PROFILES_FILE", tmp_path / "data" / "profiles.json"
            ), mock.patch.object(config, "LEGACY_CONFIG_DIR", legacy):
                loaded = config.load_profiles()
                self.assertIn("old", loaded)
                self.assertEqual(loaded["old"].host, "1.2.3.4")
                # 写入落在新的 data 目录，不覆盖旧配置
                config.upsert_profile(config.Profile(name="new", host="5.6.7.8"))
                self.assertTrue((tmp_path / "data" / "profiles.json").exists())
                self.assertIn("new", config.load_profiles())

    def test_default_key_prefers_project_keys_dir(self):
        with tempfile.TemporaryDirectory() as tmp:
            keys = Path(tmp)
            (keys / "id_ed25519").write_text("dummy", encoding="utf-8")
            with mock.patch.object(cli, "KEYS_DIR", keys):
                self.assertEqual(cli._default_key_path(), str(keys / "id_ed25519"))

    def test_load_private_key_resolves_relative_path(self):
        from deploykit.ssh import SSHError, _load_private_key

        with tempfile.TemporaryDirectory() as tmp:
            with mock.patch.object(config, "PROJECT_ROOT", Path(tmp)):
                with self.assertRaises(SSHError) as cm:
                    _load_private_key("keys/not-exist")
                self.assertIn("私钥文件不存在", str(cm.exception))
                self.assertIn(str(Path(tmp)), str(cm.exception))


class TestLaunchers(unittest.TestCase):
    """bat 启动器：必须能在无 Python、且路径含空格的机器上直接用便携 runtime。"""

    def _bat(self, name: str) -> str:
        raw = (config.PROJECT_ROOT / name).read_bytes()
        self.assertTrue(all(b < 128 for b in raw), f"{name} 应保持纯 ASCII")
        self.assertIn(b"\r\n", raw, f"{name} 应使用 CRLF 换行")
        return raw.decode("ascii")

    def test_cli_bat_quotes_python_path_and_checks_paramiko(self):
        text = self._bat("deploy_cli.bat")
        self.assertIn('if exist "%~dp0runtime\\python.exe" set "PY=%~dp0runtime\\python.exe"', text)
        # 解释器路径必须带引号调用，否则路径含空格时（U 盘 / 目录改名）会找不到解释器
        self.assertIn('"%PY%" %PYARGS% -c "import sys, paramiko"', text)
        self.assertIn('"%PY%" %PYARGS% "%~dp0deploy.py" %*', text)
        self.assertNotIn("\n%PY%", text)

    def test_gui_bat_quotes_python_path_and_checks_paramiko(self):
        text = self._bat("deploy_gui.bat")
        self.assertIn('if exist "%~dp0runtime\\python.exe" set "PY=%~dp0runtime\\python.exe"', text)
        self.assertIn('"%PY%" %PYARGS% -c "import sys, paramiko"', text)
        self.assertIn('"%PY%" %PYARGS% "%~dp0deploy_gui.py" %*', text)
        self.assertNotIn("\n%PY%", text)

    def test_runtime_python_imports_paramiko(self):
        exe = config.PROJECT_ROOT / "runtime" / "python.exe"
        if not exe.exists():
            self.skipTest("便携 runtime 未生成")
        env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "PYTHONHOME")}
        env["PATH"] = r"C:\Windows\System32;C:\Windows"
        out = subprocess.run(
            [str(exe), "-c", "import sys, ssl, ctypes, paramiko, cryptography; print(sys.version.split()[0])"],
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        self.assertEqual(out.returncode, 0, out.stderr)
        self.assertTrue(out.stdout.strip())


if __name__ == "__main__":
    unittest.main(verbosity=2)

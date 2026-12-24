"""连接配置与数据目录。

数据目录默认跟随项目目录：`<项目根>/data`（profiles.json、plugins/），
因此整个文件夹拷到 U 盘、换台机器、换盘符都能带着走；可用环境变量 DEPLOYKIT_HOME 覆盖。
旧版本保存在 `~/.deploykit` 的配置在 data 目录不存在时仍会被读取（只读兼容）。
"""

from __future__ import annotations

import base64
import json
import os
from dataclasses import asdict, dataclass
from pathlib import Path

# 项目根目录（deploykit 包的上一级，即 deploy.py 所在目录）
PROJECT_ROOT = Path(__file__).resolve().parent.parent
LEGACY_CONFIG_DIR = Path.home() / ".deploykit"


def _resolve_data_dir() -> Path:
    env = os.environ.get("DEPLOYKIT_HOME", "").strip()
    if env:
        return Path(env).expanduser().resolve()
    return PROJECT_ROOT / "data"


CONFIG_DIR = _resolve_data_dir()
PROFILES_FILE = CONFIG_DIR / "profiles.json"
PLUGIN_DIR = CONFIG_DIR / "plugins"
KEYS_DIR = PROJECT_ROOT / "keys"


def resolve_key_path(path: str) -> str:
    """展开 ~ 与环境变量；相对路径按项目根目录解析（便于 U 盘携带密钥）。"""
    p = os.path.expandvars(os.path.expanduser(str(path or "").strip()))
    if not p:
        return ""
    pp = Path(p)
    if not pp.is_absolute():
        pp = PROJECT_ROOT / pp
    return str(pp)


def relativize_key_path(path: str) -> str:
    """把项目目录内的密钥路径存成相对路径，换盘符/换机器仍可用；项目外路径原样返回。"""
    if not path:
        return ""
    try:
        abs_path = Path(resolve_key_path(path)).resolve()
        rel = abs_path.relative_to(PROJECT_ROOT)
        return rel.as_posix()
    except Exception:
        return path


@dataclass
class Profile:
    name: str
    host: str
    port: int = 22
    user: str = "root"
    auth: str = "key"  # key | password
    key_path: str = ""
    password_enc: str = ""  # 可选：base64 混淆保存，仅在显式选择保存时写入

    def password(self) -> str | None:
        if not self.password_enc:
            return None
        try:
            return base64.b64decode(self.password_enc.encode()).decode()
        except Exception:
            return None


def load_profiles() -> dict[str, Profile]:
    file = PROFILES_FILE
    if not file.exists():
        legacy = LEGACY_CONFIG_DIR / "profiles.json"
        if not legacy.exists():
            return {}
        file = legacy
    try:
        raw = json.loads(file.read_text(encoding="utf-8"))
    except Exception:
        return {}
    out: dict[str, Profile] = {}
    for item in raw.get("profiles", []):
        try:
            out[item["name"]] = Profile(**item)
        except Exception:
            continue
    return out


def save_profiles(profiles: dict[str, Profile]) -> None:
    CONFIG_DIR.mkdir(parents=True, exist_ok=True)
    data = {"profiles": [asdict(p) for p in profiles.values()]}
    PROFILES_FILE.write_text(json.dumps(data, ensure_ascii=False, indent=2), encoding="utf-8")
    try:
        PROFILES_FILE.chmod(0o600)
    except Exception:
        pass


def upsert_profile(profile: Profile) -> None:
    profiles = load_profiles()
    profiles[profile.name] = profile
    save_profiles(profiles)


def delete_profile(name: str) -> bool:
    profiles = load_profiles()
    if name not in profiles:
        return False
    del profiles[name]
    save_profiles(profiles)
    return True


def encode_password(password: str) -> str:
    return base64.b64encode(password.encode()).decode()

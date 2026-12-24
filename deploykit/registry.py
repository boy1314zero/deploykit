"""插件/模块自动发现。

1. 内置：扫描包内所有子模块并导入（模块顶部的 @register_deployer / @register_auditor 完成注册）。
2. 用户插件：扫描 <数据目录>/plugins/*.py（默认 <项目根>/data/plugins，可用 DEPLOYKIT_HOME 覆盖；
   旧版本目录 ~/.deploykit/plugins 仍会兼容加载），导入后同样通过装饰器注册。
"""

from __future__ import annotations

import importlib
import importlib.util
import pkgutil
import sys
from pathlib import Path

from .config import LEGACY_CONFIG_DIR, PLUGIN_DIR


def load_plugins(pkg_name: str, skip: set[str] | None = None) -> None:
    skip = skip or set()
    try:
        pkg = importlib.import_module(pkg_name)
    except Exception as e:  # pragma: no cover
        print(f"[!] 加载模块包 {pkg_name} 失败: {e}", file=sys.stderr)
        return
    for mod in pkgutil.iter_modules(pkg.__path__):
        if mod.name in skip or mod.name.startswith("_"):
            continue
        try:
            importlib.import_module(f"{pkg_name}.{mod.name}")
        except Exception as e:  # pragma: no cover
            print(f"[!] 加载部署器模块 {mod.name} 失败: {e}", file=sys.stderr)
    _load_user_plugins()


def _load_user_plugins() -> None:
    dirs = [PLUGIN_DIR]
    legacy = LEGACY_CONFIG_DIR / "plugins"
    if legacy != PLUGIN_DIR:
        dirs.append(legacy)
    for plugin_dir in dirs:
        if not plugin_dir.is_dir():
            continue
        for file in sorted(plugin_dir.glob("*.py")):
            if file.name.startswith("_"):
                continue
            mod_name = f"deploykit_user_plugin_{file.stem}"
            if mod_name in sys.modules:
                continue
            try:
                spec = importlib.util.spec_from_file_location(mod_name, file)
                if spec is None or spec.loader is None:
                    continue
                module = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = module
                spec.loader.exec_module(module)
            except Exception as e:  # pragma: no cover
                print(f"[!] 加载用户插件 {Path(file).name} 失败: {e}", file=sys.stderr)

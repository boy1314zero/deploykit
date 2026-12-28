"""DeployKit 图形界面服务端（兼容门面模块）。

具体实现拆分在 ``deploykit/gui/`` 子包：

- ``gui/constants.py`` 常量（采样间隔、批量动作、旧版提示）
- ``gui/assets.py``    静态资源拼装（内联 CSS/JS）与服务端构建号
- ``gui/streams.py``   远端输出流适配
- ``gui/state.py``     ``AppState``：连接、后台任务、批量执行
- ``gui/routes.py``    HTTP 路由 ``Handler``
- ``gui/server.py``    ``GUIServer`` 与 ``main`` 启动入口

本模块保留全部公开/半公开名字的导出，供入口脚本与测试使用；
测试里 ``patch("deploykit.gui_server.<name>")`` 依赖子包内通过 ``_g()``
延迟读取本模块属性，因此这些名字必须在下面保持导入。
"""

from __future__ import annotations

from .batch import parse_targets
from .checks import FAIL, INFO, PASS, WARN, get_auditors
from .cli import _default_key_path, _parse_ports
from .config import (
    KEYS_DIR,
    PLUGIN_DIR,
    Profile,
    delete_profile,
    encode_password,
    load_profiles,
    relativize_key_path,
    resolve_key_path,
    upsert_profile,
)
from .containers import (
    ACTIONS as CONTAINER_ACTIONS,
    container_action,
    container_actions,
    container_logs,
    deploy_container,
    deploy_containers,
    list_containers,
    parse_bulk_specs,
    replace_container,
    upgrade_container,
    upgrade_containers,
    validate_deploy_spec,
    validate_image,
    validate_name,
    validate_names,
    validate_spec_list,
    validate_tag,
)
from .core import run_auditors, run_deployers, summarize
from .deployers import DeployContext, get_deployer, get_deployers, inspect_all
from .gui.assets import (
    CSS_FILE,
    HTML_FILE,
    JS_DIR,
    JS_FILES,
    SERVER_BUILD,
    STATIC_DIR,
    _SERVER_FILE,
    _source_build,
    render_page,
)
from .gui.constants import BATCH_ACTIONS, STATS_INTERVAL, STALE_HINT
from .gui.routes import Handler, _check_versions
from .gui.server import GUIServer, main
from .gui.state import AppState
from .gui.streams import _LogStream, _PrefixedStream
from .hardening import apply_firewall_baseline, apply_ssh_hardening
from .picker import pick_file
from .ssh import SSHCancelled, SSHError, SSHSession
from .system import collect_resources, detect_system
from .timesync import sync_server_time

__all__ = [
    "AppState",
    "BATCH_ACTIONS",
    "GUIServer",
    "Handler",
    "HTML_FILE",
    "SERVER_BUILD",
    "STALE_HINT",
    "STATS_INTERVAL",
    "_check_versions",
    "_source_build",
    "main",
    "render_page",
]

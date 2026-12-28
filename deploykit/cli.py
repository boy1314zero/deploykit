"""DeployKit 命令行入口（兼容门面模块）。

具体实现拆分在同级模块：

- ``cli_common.py``     通用工具、连接配置向导与交互模式 ``cmd_interactive``
- ``cli_run.py``        参数解析、连接、``run`` / ``audit`` / ``synctime`` 及子命令分发 ``main``
- ``cli_containers.py`` Docker 容器管理子命令 ``_cmd_containers``

本模块保留全部公开/半公开名字的导出，供入口脚本与测试使用；
子模块内通过 ``_cli()`` 延迟读取本模块属性，因此测试里
``patch("deploykit.cli.<name>")`` / ``patch.object(cli, "KEYS_DIR", ...)`` 仍然生效。
"""

from __future__ import annotations

import argparse
import getpass
import os
import re
import sys

from . import __version__, ui
from .batch import Target, parse_hosts_text
from .checks import FAIL, INFO, PASS, WARN, get_auditors
from .cli_common import (
    _ask_versions,
    _choose_profile,
    _default_key_path,
    _make_session,
    _new_profile_wizard,
    _parse_ports,
    _parse_versions,
    _print_inventory,
    _print_system,
    _probe_label,
    _prompt_password,
    _validate_versions,
    cmd_interactive,
)
from .cli_containers import (
    _cmd_containers,
    _containers_on_ctx,
    _load_spec_file,
    _print_container_result,
    _print_container_table,
    _print_image_table,
)
from .cli_run import (
    _add_conn_args,
    _cmd_list,
    _cmd_profiles,
    _cmd_run,
    _cmd_synctime,
    _collect_targets,
    _dispatch,
    _is_plain_target,
    _print_batch_summary,
    _run_on_target,
    _session_from_args,
    _session_for_target,
    build_parser,
    main,
)
from .config import (
    KEYS_DIR,
    PLUGIN_DIR,
    Profile,
    delete_profile,
    encode_password,
    load_profiles,
    relativize_key_path,
    upsert_profile,
)
from .containers import (
    ACTION_LABELS,
    container_action,
    container_actions,
    container_logs,
    deploy_container,
    deploy_containers,
    list_containers,
    list_images,
    parse_bulk_specs,
    replace_container,
    upgrade_container,
    upgrade_containers,
    validate_deploy_spec,
    validate_spec_list,
)
from .core import print_findings, run_auditors, run_deployers, summarize
from .deployers import DeployContext, get_deployer, get_deployers, inspect_all
from .hardening import apply_firewall_baseline, apply_ssh_hardening
from .ssh import SSHCancelled, SSHError, SSHSession
from .system import collect_resources, detect_system
from .timesync import sync_server_time

__all__ = ["build_parser", "cmd_interactive", "main"]

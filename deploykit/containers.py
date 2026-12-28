"""Docker 容器管理（兼容入口）：实际实现拆分在 container_* 模块中。

- container_spec.py    参数校验与解析（容器名/镜像/端口/卷/环境变量/批量规格）
- container_config.py  docker inspect 配置还原与 docker run 参数构造
- container_ops.py     容器查询、部署、升级、替换（安全重建 + 回滚）、启停删除、日志
- container_batch.py   多容器批量部署 / 升级 / 启停删除
"""

from __future__ import annotations

from .container_batch import container_actions, deploy_containers, upgrade_containers
from .container_config import _spec_run_args, _run_cmd, build_run_args, extract_container_spec
from .container_ops import (
    _recreate,
    container_action,
    container_logs,
    deploy_container,
    image_id,
    inspect_container,
    list_containers,
    list_images,
    pull_image,
    replace_container,
    upgrade_container,
)
from .container_spec import (
    ACTIONS,
    ACTION_LABELS,
    merge_env,
    normalize_image,
    parse_bulk_specs,
    parse_env_entries,
    parse_ports_spec,
    parse_volumes_spec,
    validate_deploy_spec,
    validate_image,
    validate_name,
    validate_names,
    validate_network,
    validate_restart,
    validate_spec_list,
    validate_tag,
)

__all__ = [
    "ACTIONS", "ACTION_LABELS", "build_run_args", "container_action", "container_actions", "container_logs",
    "deploy_container", "deploy_containers", "extract_container_spec", "image_id", "inspect_container",
    "list_containers", "list_images", "merge_env", "normalize_image", "parse_bulk_specs", "parse_env_entries",
    "parse_ports_spec", "parse_volumes_spec", "pull_image", "replace_container", "upgrade_container",
    "upgrade_containers", "validate_deploy_spec", "validate_image", "validate_name", "validate_names",
    "validate_network", "validate_restart", "validate_spec_list", "validate_tag",
]

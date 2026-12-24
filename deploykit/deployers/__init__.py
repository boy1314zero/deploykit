"""DeployKit 部署器包。导入本包会自动加载内置部署器与用户插件。"""

from .base import (  # noqa: F401
    DeployContext,
    DeployError,
    Deployer,
    cmd_version,
    enable_service,
    get_deployer,
    get_deployers,
    has_command,
    inspect_all,
    pkg_install,
    probe_service,
    register_deployer,
    service_active,
    try_install,
)
from ..registry import load_plugins  # noqa: E402

load_plugins("deploykit.deployers", skip={"base", "registry"})

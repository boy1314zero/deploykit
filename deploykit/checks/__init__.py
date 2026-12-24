"""复查项包。导入时自动加载内置复查项与用户插件。"""

from .base import (  # noqa: F401
    FAIL,
    INFO,
    PASS,
    SEVERITY,
    WARN,
    Auditor,
    Finding,
    get_auditor,
    get_auditors,
    register_auditor,
)
from ..registry import load_plugins  # noqa: E402

load_plugins("deploykit.checks", skip={"base"})

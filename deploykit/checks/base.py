"""复查项基类与结果模型。"""

from __future__ import annotations

from abc import ABC, abstractmethod
from dataclasses import dataclass, field

from ..deployers.base import DeployContext

PASS = "PASS"
WARN = "WARN"
FAIL = "FAIL"
INFO = "INFO"

SEVERITY = {FAIL: 0, WARN: 1, INFO: 2, PASS: 3}


@dataclass
class Finding:
    level: str
    item: str
    detail: str
    advice: str = ""
    auditor: str = ""


class Auditor(ABC):
    """一个复查项。新增复查项：继承本类并用 @register_auditor 注册。"""

    id: str = ""
    name: str = ""
    description: str = ""
    order: int = 50

    @abstractmethod
    def run(self, ctx: DeployContext) -> list[Finding]:
        ...


_AUDITORS: dict[str, Auditor] = {}


def register_auditor(cls):
    inst = cls()
    if not inst.id:
        raise ValueError(f"{cls.__name__} 缺少 id")
    _AUDITORS[inst.id] = inst
    return cls


def get_auditors() -> list[Auditor]:
    return sorted(_AUDITORS.values(), key=lambda a: (a.order, a.id))


def get_auditor(auditor_id: str):
    return _AUDITORS.get(auditor_id)

"""宿主提交的任务契约和 Worker 能力登记，不从模型输出授予权限。"""

from dataclasses import asdict, dataclass, field
import math
import re

from ..planning_system.models import TaskSpec
from ..runtime.models import RunLimits
from ..tool_system.validation import PERMISSIONS


def identifier(value: str) -> None:
    if not isinstance(value, str) or re.fullmatch(r"[a-zA-Z0-9_.-]{1,100}", value) is None:
        raise ValueError("ID 必须是 1～100 位字母、数字、点、下划线或连字符")


def names(values) -> frozenset[str]:
    if isinstance(values, str):
        raise ValueError("名称集合不能是字符串")
    result = frozenset(values)
    for value in result:
        identifier(value)
    return result


@dataclass(frozen=True)
class AgentDescriptor:
    agent_id: str
    role: str
    capabilities: frozenset[str]
    tool_names: frozenset[str] = frozenset()
    permissions: frozenset[str] = frozenset({"read_only"})
    max_concurrency: int = 1

    def __post_init__(self):
        identifier(self.agent_id)
        identifier(self.role)
        for key in ("capabilities", "tool_names", "permissions"):
            object.__setattr__(self, key, names(getattr(self, key)))
        if not self.permissions <= PERMISSIONS:
            raise ValueError("未知权限")
        if type(self.max_concurrency) is not int or self.max_concurrency < 1:
            raise ValueError("并发数必须是正整数")


@dataclass(frozen=True)
class AgentTask:
    task_id: str
    task: TaskSpec
    role: str
    required_capabilities: frozenset[str]
    allowed_tools: frozenset[str] = frozenset()
    allowed_permissions: frozenset[str] = frozenset({"read_only"})
    depends_on: tuple[str, ...] = ()
    limits: RunLimits = field(default_factory=RunLimits)

    def __post_init__(self):
        identifier(self.task_id)
        identifier(self.role)
        if not isinstance(self.task, TaskSpec) or not isinstance(self.limits, RunLimits):
            raise ValueError("子任务必须使用 TaskSpec 和 RunLimits")
        for key in ("required_capabilities", "allowed_tools", "allowed_permissions"):
            object.__setattr__(self, key, names(getattr(self, key)))
        if not self.allowed_permissions <= PERMISSIONS:
            raise ValueError("未知权限")
        if isinstance(self.depends_on, str):
            raise ValueError("依赖必须是 ID 集合")
        object.__setattr__(self, "depends_on", tuple(self.depends_on))
        if len(set(self.depends_on)) != len(self.depends_on):
            raise ValueError("重复依赖")
        for dependency in self.depends_on:
            identifier(dependency)

    def to_dict(self):
        data = asdict(self)
        for key in ("required_capabilities", "allowed_tools", "allowed_permissions"):
            data[key] = sorted(data[key])
        return data

    @classmethod
    def from_dict(cls, data):
        data = dict(data)
        data["task"] = TaskSpec(**data["task"])
        data["limits"] = RunLimits(**data["limits"])
        return cls(**data)


@dataclass(frozen=True)
class TeamPolicy:
    max_parallel: int = 2
    max_tasks: int = 20
    max_model_calls: int = 120
    max_tool_calls: int = 120
    max_seconds: float = 600
    lease_seconds: float = 30
    max_deliveries: int = 3
    dependency_chars: int = 6000

    def __post_init__(self):
        for key in ("max_parallel", "max_tasks", "max_model_calls", "max_tool_calls",
                    "max_deliveries", "dependency_chars"):
            if type(getattr(self, key)) is not int or getattr(self, key) < 1:
                raise ValueError(f"{key} 必须是正整数")
        for key in ("max_seconds", "lease_seconds"):
            value = getattr(self, key)
            if type(value) not in (int, float) or not math.isfinite(value) or value <= 0:
                raise ValueError(f"{key} 必须是有限正数")


@dataclass(frozen=True)
class Delivery:
    message_id: str
    team_id: str
    task_id: str
    agent_id: str
    lease_token: str
    attempt: int


class LeaseLost(RuntimeError):
    pass

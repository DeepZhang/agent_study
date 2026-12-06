from dataclasses import dataclass, field

from .errors import ToolFailure
from .models import ToolSpec
from .validation import PERMISSIONS


@dataclass(frozen=True)
class ToolPolicy:
    """实例级允许列表；未来需要按用户或任务授权时替换此策略。"""

    allowed_tools: frozenset[str] = field(default_factory=frozenset)
    allowed_permissions: frozenset[str] = field(default_factory=lambda: frozenset({"read_only"}))

    def __post_init__(self) -> None:
        if isinstance(self.allowed_tools, str) or isinstance(self.allowed_permissions, str):
            raise ValueError("允许列表必须是名称集合，不能是字符串")
        object.__setattr__(self, "allowed_tools", frozenset(self.allowed_tools))
        object.__setattr__(self, "allowed_permissions", frozenset(self.allowed_permissions))
        if not self.allowed_permissions <= PERMISSIONS:
            raise ValueError("允许列表包含未知权限类别")

    def permits(self, spec: ToolSpec) -> bool:
        return spec.name in self.allowed_tools and spec.permission in self.allowed_permissions

    def check(self, spec: ToolSpec) -> None:
        if not self.permits(spec):
            raise ToolFailure("PERMISSION_DENIED", "当前执行策略不允许调用此工具")

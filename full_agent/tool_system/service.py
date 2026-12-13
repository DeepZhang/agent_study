from typing import Callable, Protocol

from ..core.models import ExecutionContext
from .models import ToolCall, ToolResult, ToolSpec


class ToolService(Protocol):
    def register(self, spec: ToolSpec, handler: Callable[..., object]) -> None:
        """注册工具；具体实现需拒绝名称冲突。"""
        ...

    def list_specs(self) -> list[ToolSpec]: ...

    def find_spec(self, name: str) -> ToolSpec | None:
        """返回已注册且当前策略允许的工具定义。"""
        ...

    def execute(self, call: ToolCall, context: ExecutionContext) -> ToolResult:
        """校验参数和权限，再受控执行；业务失败作为结果返回。"""
        ...

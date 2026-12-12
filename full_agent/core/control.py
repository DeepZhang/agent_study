"""下层操作依赖的预算接口；实际计数与停止策略由 Runtime 实现。"""

from typing import Protocol

from .models import ExecutionContext
from ..llm.client import ModelClient, ModelResponse
from ..tool_system.models import ToolCall, ToolResult
from ..tool_system.service import ToolService


class OperationControl(Protocol):
    def check(self) -> None: ...

    def record(self, item: dict) -> None: ...

    def respond(self, model: ModelClient, request: dict, *, context_items=None) -> ModelResponse: ...

    def execute_tool(self, tools: ToolService, call: ToolCall, context: ExecutionContext) -> ToolResult: ...

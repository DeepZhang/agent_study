from copy import deepcopy
from dataclasses import dataclass
from typing import Callable

from .errors import ToolDefinitionError
from .models import ToolSpec
from .validation import validate_definition


@dataclass(frozen=True)
class RegisteredTool:
    spec: ToolSpec
    handler: Callable[..., object]


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, RegisteredTool] = {}

    def register(self, spec: ToolSpec, handler: Callable[..., object]) -> None:
        validate_definition(spec, handler)
        if spec.name in self._tools:
            raise ToolDefinitionError(f"工具名称重复：{spec.name}")
        self._tools[spec.name] = RegisteredTool(deepcopy(spec), handler)

    def get(self, name: str) -> RegisteredTool | None:
        tool = self._tools.get(name)
        return RegisteredTool(deepcopy(tool.spec), tool.handler) if tool else None

    def list_specs(self) -> list[ToolSpec]:
        return [deepcopy(tool.spec) for tool in self._tools.values()]

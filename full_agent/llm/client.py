from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass
class ModelResponse:
    """保留模型原生输出，避免丢失 call_id、reasoning 等协议字段。"""

    status: str
    output: list[dict[str, Any]] = field(default_factory=list)
    text: str = ""
    usage: dict[str, Any] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict)


class ModelClient(Protocol):
    def respond(self, request: dict[str, Any]) -> ModelResponse:
        """发送包含 model、instructions、tools、input 等字段的请求。"""
        ...

from dataclasses import dataclass, field
from typing import Any

from ..core.models import SourceRef


@dataclass(frozen=True)
class ToolSpec:
    name: str
    description: str
    parameters: dict[str, Any]
    permission: str = "read_only"
    idempotent: bool = False
    # 当前同步执行器无法强制中断 Python 函数；启用超时需换执行后端。
    timeout_seconds: float | None = None


@dataclass(frozen=True)
class ToolCall:
    call_id: str
    name: str
    arguments: str  # 原始 JSON 字符串，执行前校验


@dataclass
class ToolResult:
    call_id: str
    success: bool
    data: Any = None
    error: str | None = None
    retryable: bool = False
    elapsed_ms: float = 0.0
    sources: list[SourceRef] = field(default_factory=list)
    error_code: str | None = None

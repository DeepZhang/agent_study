from dataclasses import dataclass, field
from typing import Any


@dataclass(frozen=True)
class SourceRef:
    """消息、文档片段或工具产物的可追溯引用。"""

    source_id: str
    kind: str
    location: str | None = None


@dataclass(frozen=True)
class ExecutionContext:
    user_id: str
    session_id: str
    run_id: str


@dataclass
class AgentEvent:
    """仅记录可观察的执行信息，载荷不得包含密钥。"""

    run_id: str
    name: str
    payload: dict[str, Any] = field(default_factory=dict)

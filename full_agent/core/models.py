from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4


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
    """一次可查询的执行事件。

    ``event_id`` 标识这一条记录；``span_id`` 标识它属于哪一次动作，
    例如一次模型请求或一次工具执行的 started/completed 两条事件。事件
    只携带公开的执行元数据，不代表模型不可见的内部推理。
    """

    run_id: str
    name: str
    payload: dict[str, Any] = field(default_factory=dict)
    event_id: str = field(default_factory=lambda: str(uuid4()))
    timestamp: str = field(default_factory=lambda: datetime.now(timezone.utc).isoformat())
    span_id: str | None = None
    parent_span_id: str | None = None
    session_id: str | None = None

"""Observability 对外协议：事件写入与查询。"""

from typing import Protocol

from ..core.models import AgentEvent


class EventSink(Protocol):
    def emit(self, event: AgentEvent) -> None:
        """接收一条执行事件；实现负责脱敏后再持久化。"""
        ...


class EventQuery(Protocol):
    def query(
        self, *, event_id: str | None = None, run_id: str | None = None,
        session_id: str | None = None, span_id: str | None = None,
        call_id: str | None = None, tool_id: str | None = None,
        tool_name: str | None = None, name: str | None = None,
    ) -> list[AgentEvent]:
        """按事件、运行、动作 span 或工具调用标识查询并按记录顺序返回。"""
        ...

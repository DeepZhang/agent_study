from typing import Protocol

from ..core.models import AgentEvent


class EventSink(Protocol):
    def emit(self, event: AgentEvent) -> None:
        """记录前过滤密钥等敏感字段；不伪造模型不可见的内部推理。"""
        ...

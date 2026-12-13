from typing import Protocol

from .models import ContextRequest, ContextSnapshot


class ContextService(Protocol):
    def build(self, request: ContextRequest) -> ContextSnapshot:
        """收集、筛选、摘要、组装，再检查总预算与工具调用关联。"""
        ...

    def inspect(self, snapshot_id: str) -> ContextSnapshot:
        """返回已保存的快照，解释本轮实际使用了哪些内容。"""
        ...

    def resolve_compressed(self, summary_item_id: str): ...

    def observe_usage(self, snapshot_id: str, usage: dict) -> None: ...

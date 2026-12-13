"""可观测事件与动作 span 的标识生成。"""

from uuid import uuid4


def new_span_id() -> str:
    """生成一次模型、工具或上下文动作的关联 ID。"""
    return str(uuid4())

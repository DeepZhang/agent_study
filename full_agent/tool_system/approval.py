"""敏感工具批准协议；批准发生在权限检查和参数校验之后、handler 之前。"""

from dataclasses import dataclass
from typing import Callable, Protocol

from ..core.models import ExecutionContext
from .models import ToolCall, ToolSpec


@dataclass(frozen=True)
class ApprovalRequest:
    context: ExecutionContext
    spec: ToolSpec
    call: ToolCall
    arguments: dict


@dataclass(frozen=True)
class ApprovalDecision:
    approved: bool
    reason: str = ""
    code: str = "APPROVAL_DENIED"


class ToolApproval(Protocol):
    def decide(self, request: ApprovalRequest) -> ApprovalDecision: ...


class CallbackApproval:
    def __init__(self, callback: Callable[[ApprovalRequest], ApprovalDecision | bool]):
        if not callable(callback):
            raise ValueError("批准回调必须可调用")
        self.callback = callback

    def decide(self, request: ApprovalRequest) -> ApprovalDecision:
        value = self.callback(request)
        if isinstance(value, bool):
            return ApprovalDecision(value)
        if not isinstance(value, ApprovalDecision):
            raise TypeError("批准回调必须返回 ApprovalDecision 或 bool")
        return value

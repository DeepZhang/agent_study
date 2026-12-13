"""同步执行器：不联网请求模型、不自动重试、不伪装提供强制中断。"""

import inspect
import json
import logging
from time import perf_counter
from typing import Callable

from ..core.models import AgentEvent, ExecutionContext
from ..observability.ids import new_span_id
from ..observability.service import EventSink
from .approval import ApprovalDecision, ApprovalRequest, ToolApproval
from .errors import ToolFailure
from .models import ToolCall, ToolResult, ToolSpec
from .policy import ToolPolicy
from .registry import ToolRegistry
from .validation import parse_arguments


logger = logging.getLogger(__name__)


class ToolExecutor:
    def __init__(self, registry: ToolRegistry | None = None, policy: ToolPolicy | None = None,
                 events: EventSink | None = None, *, max_arguments_bytes: int = 65536,
                 max_output_bytes: int = 65536, approval: ToolApproval | None = None,
                 approval_permissions: frozenset[str] = frozenset({"write", "destructive"})):
        if max_arguments_bytes <= 0 or max_output_bytes <= 0:
            raise ValueError("输入和输出长度限制必须为正数")
        self.registry = registry if registry is not None else ToolRegistry()
        self.policy = policy if policy is not None else ToolPolicy()
        self.events = events
        self.approval = approval
        if isinstance(approval_permissions, str):
            raise ValueError("批准权限集合不能是字符串")
        self.approval_permissions = frozenset(approval_permissions)
        if not self.approval_permissions <= {"write", "destructive"}:
            raise ValueError("批准权限只适用于 write 或 destructive")
        self.max_arguments_bytes = max_arguments_bytes
        self.max_output_bytes = max_output_bytes

    def register(self, spec: ToolSpec, handler: Callable[..., object]) -> None:
        self.registry.register(spec, handler)

    def list_specs(self) -> list[ToolSpec]:
        """只向当前执行环境公开实际允许调用的工具。"""
        return [spec for spec in self.registry.list_specs() if self.policy.permits(spec)]

    def find_spec(self, name: str) -> ToolSpec | None:
        """返回当前执行环境允许的工具定义，供预算与恢复策略检查。"""
        registered = self.registry.get(name)
        return registered.spec if registered is not None and self.policy.permits(registered.spec) else None

    def _emit(self, context: ExecutionContext, name: str, payload: dict, *, span_id: str) -> None:
        if self.events is None:
            return
        try:
            self.events.emit(AgentEvent(run_id=context.run_id, name=name, payload=payload,
                                       span_id=span_id, session_id=context.session_id))
        except Exception:
            # 日志后端失败不能触发工具重放，尤其是带副作用的动作。
            logger.warning("工具事件记录失败；未重试工具调用")

    def execute(self, call: ToolCall, context: ExecutionContext) -> ToolResult:
        start = perf_counter()
        span_id = new_span_id()
        metadata = {"tool": call.name, "tool_name": call.name,
                    "call_id": call.call_id, "tool_id": call.call_id}
        self._emit(context, "tool.started", metadata.copy(), span_id=span_id)
        arguments_data = None
        execution_started = False
        try:
            if not isinstance(call.call_id, str) or not call.call_id.strip():
                raise ToolFailure("INVALID_CALL", "工具调用必须包含非空 call_id")
            if not isinstance(call.name, str) or not call.name:
                raise ToolFailure("INVALID_CALL", "工具调用必须包含工具名称")
            tool = self.registry.get(call.name)
            if tool is None:
                raise ToolFailure("UNKNOWN_TOOL", "请求的工具未注册")
            arguments = parse_arguments(call.arguments, tool.spec.parameters, self.max_arguments_bytes)
            arguments_data = arguments
            self.policy.check(tool.spec)
            if self.approval is not None and tool.spec.permission in self.approval_permissions:
                decision = self.approval.decide(ApprovalRequest(
                    context=context, spec=tool.spec, call=call, arguments=arguments
                ))
                if not isinstance(decision, ApprovalDecision):
                    raise ToolFailure("INVALID_APPROVAL", "批准器返回了无效结果")
                if not decision.approved:
                    raise ToolFailure(
                        decision.code or "APPROVAL_DENIED",
                        decision.reason or "敏感工具调用未获批准",
                    )
            execution_started = True
            data = tool.handler(**arguments)
            if inspect.isawaitable(data):
                if inspect.iscoroutine(data):
                    data.close()
                raise ToolFailure("INVALID_OUTPUT", "同步工具不能返回异步对象")
            try:
                encoded = json.dumps(data, ensure_ascii=False, allow_nan=False)
                size = len(encoded.encode("utf-8"))
            except (TypeError, ValueError, OverflowError, RecursionError, UnicodeError) as error:
                raise ToolFailure("INVALID_OUTPUT", "工具返回值必须可序列化为有限 JSON") from error
            if size > self.max_output_bytes:
                raise ToolFailure("OUTPUT_TOO_LARGE", "工具已执行，但结果超过长度限制；未自动重试")
            result = ToolResult(call_id=call.call_id, success=True, data=data)
        except ToolFailure as error:
            result = ToolResult(call_id=call.call_id, success=False, error_code=error.code,
                                error=str(error), retryable=error.retryable)
        except Exception:
            # 仅本地诊断日志保存堆栈；不把异常文本和参数交给模型或事件后端。
            logger.exception("工具执行出现意外异常")
            result = ToolResult(call_id=call.call_id, success=False,
                                error_code="EXECUTION_ERROR", error="工具执行失败，请查看本地诊断日志")
        result.elapsed_ms = (perf_counter() - start) * 1000
        self._emit(context, "tool.completed" if result.success else "tool.failed",
                   {**metadata, "success": result.success, "error_code": result.error_code,
                    "elapsed_ms": result.elapsed_ms, "execution_started": execution_started,
                    "arguments": arguments_data, "result": result.data if result.success else None},
                   span_id=span_id)
        return result

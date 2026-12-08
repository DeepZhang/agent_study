"""预算在真实操作前计数；时间限制是操作边界检查，不伪装为强制中断。"""

from copy import deepcopy
from dataclasses import asdict
import json
from time import monotonic

from ..planning_system.errors import InvalidModelOutput
from ..planning_system.models import ExecutedTool


class BudgetExceeded(Exception):
    pass


class RunControl:
    def __init__(self, state, limits, memory=None, *, clock=monotonic):
        self.state, self.limits, self.memory, self.clock = state, limits, memory, clock
        self.deadline = clock() + limits.max_seconds

    def check(self) -> None:
        if self.clock() >= self.deadline:
            raise BudgetExceeded("max_seconds")

    def charge(self, counter: str, limit: str) -> None:
        self.check()
        if getattr(self.state, counter) >= getattr(self.limits, limit):
            raise BudgetExceeded(limit)
        setattr(self.state, counter, getattr(self.state, counter) + 1)

    def record(self, item: dict) -> None:
        self.state.history.append(deepcopy(item))
        if self.memory is not None:
            ctx = self.state.context
            self.memory.append_message(ctx.user_id, ctx.session_id, item, run_id=ctx.run_id)

    def respond(self, model, request):
        if len(json.dumps(request, ensure_ascii=False, allow_nan=False).encode()) > 1048576:
            raise InvalidModelOutput("本次请求超过学习版载荷上限，需要上下文系统压缩后再执行")
        self.charge("model_call_count", "max_model_calls")
        self.record({"type": "model_request", "phase": self.state.status.value, "request": deepcopy(request)})
        response = model.respond(deepcopy(request))
        for item in response.output:
            self.record(item)
        if not response.output and response.text:
            self.record({"role": "assistant", "content": response.text})
        self.check()
        return response

    def execute_tool(self, tools, call, context):
        self.check()
        if context != self.state.context:
            raise ValueError("工具执行上下文与当前任务不一致")
        previous = self.state.executed_calls.get(call.call_id)
        if previous is not None:
            if (previous.name, previous.arguments) != (call.name, call.arguments):
                raise InvalidModelOutput("同一 call_id 被用于不同的工具调用")
            return deepcopy(previous.result)
        self.charge("tool_call_count", "max_tool_calls")
        result = tools.execute(call, context)
        # 先保留已执行证据，后续记录失败时也不能重新调用带副作用的工具。
        self.state.executed_calls[call.call_id] = ExecutedTool(call.name, call.arguments, deepcopy(result))
        self.record({"type": "executed_tool", **asdict(self.state.executed_calls[call.call_id])})
        self.check()
        return result

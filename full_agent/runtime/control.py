"""预算在真实操作前计数；时间限制是操作边界检查，不伪装为强制中断。"""

from copy import deepcopy
from dataclasses import asdict
import json
from time import monotonic

from ..planning_system.errors import InvalidModelOutput
from ..planning_system.models import ExecutedTool
from ..config import ContextConfig
from ..context_system.adapters import history_items
from ..context_system.factory import create_context_service
from ..context_system.models import ContextBudget, ContextRequest


class BudgetExceeded(Exception):
    pass


class RunControl:
    def __init__(self, state, limits, memory=None, *, clock=monotonic, context_service=None, context_config=None):
        self.state, self.limits, self.memory, self.clock = state, limits, memory, clock
        self.deadline = clock() + limits.max_seconds
        self.context_service = context_service if context_service is not None else create_context_service()
        self.context_config = context_config if context_config is not None else ContextConfig()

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

    def respond(self, model, request, *, context_items=None):
        self.check()
        if set(request)-{'model','instructions','input','tools','max_output_tokens'}:
            raise ValueError("当前上下文入口不支持这些请求字段")
        if len(json.dumps(request, ensure_ascii=False, allow_nan=False).encode()) > 1048576:
            raise InvalidModelOutput("本次请求超过学习版载荷上限，需要上下文系统压缩后再执行")
        phase = {'planning':'plan','replanning':'replan','fixing':'fix','verifying':'verify'}.get(self.state.status.value,'build')
        config = self.context_config
        output_reserve = request.get('max_output_tokens',config.output_reserve)
        budget = ContextBudget(config.window_tokens,output_reserve,config.safety_margin)
        policy = getattr(self.context_service,'policy',None)
        items = history_items(request.get('input',[]),getattr(policy,'recent_tool_groups',1))
        items.extend(context_items or [])
        snapshot = self.context_service.build(ContextRequest(self.state.context.run_id,
            request.get('model',getattr(model,'model','')),request['instructions'],budget,items,
            request.get('tools',[]),phase))
        request = snapshot.request
        self.record({'type':'context_snapshot','snapshot_id':snapshot.snapshot_id,'phase':phase,
                     'estimated_input_tokens':snapshot.estimated_input_tokens,'counter':snapshot.counter,
                     'selected_ids':snapshot.selected_ids,'excluded':snapshot.excluded,
                     'compressed_ids':snapshot.compressed_ids})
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

"""预算在真实操作前计数；时间限制是操作边界检查，不伪装为强制中断。"""

from copy import deepcopy
from dataclasses import asdict
import json
from time import monotonic, perf_counter
from typing import Callable

from ..planning_system.errors import InvalidModelOutput
from ..planning_system.models import ExecutedTool
from ..config import ContextConfig
from ..context_system.adapters import history_items
from ..context_system.factory import create_context_service
from ..context_system.models import ContextBudget, ContextRequest
from ..core.models import AgentEvent
from ..observability.ids import new_span_id
from ..observability.service import EventSink

class BudgetExceeded(Exception):
    pass


class RunCancelled(Exception):
    pass


class RunControl:
    def __init__(self, state, limits, memory=None, *, clock=monotonic, context_service=None,
                 context_config=None, events: EventSink | None = None,
                 persist: Callable[[], None] | None = None,
                 lease_check: Callable[[], None] | None = None,
                 cancel_check: Callable[[], str | None] | None = None):
        self.state, self.limits, self.memory, self.clock = state, limits, memory, clock
        self.events = events
        self.persist = persist
        self.lease_check = lease_check
        self.cancel_check = cancel_check
        self.root_span_id = new_span_id()
        self.started_at = clock()
        self.step_id: str | None = None
        self.attempt_id: str | None = None
        self.deadline = self.started_at + limits.max_seconds
        self.context_service = context_service if context_service is not None else create_context_service()
        self.context_config = context_config if context_config is not None else ContextConfig()

    def check(self) -> None:
        if self.lease_check is not None:
            self.lease_check()
        requested_reason = self.cancel_check() if self.cancel_check is not None else None
        if self.state.cancel_requested or requested_reason is not None:
            raise RunCancelled(self.state.cancel_reason or requested_reason or "cancel_requested")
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
        self.checkpoint()

    def checkpoint(self) -> None:
        """把当前已提交状态写入持久层；失败会阻止继续副作用。"""
        if self.persist is not None:
            self.persist()

    def emit(self, name: str, payload: dict, *, span_id: str | None = None,
             parent_span_id: str | None = None) -> bool:
        """发送可观测事件；后端故障不能重放或改变业务动作。"""
        if self.events is None:
            return True
        try:
            context = self.state.context
            event_payload = {
                "phase_status": self.state.status.value,
                **({"step_id": self.step_id} if self.step_id else {}),
                **({"attempt_id": self.attempt_id} if self.attempt_id else {}),
                **deepcopy(payload),
            }
            resolved_parent = None if span_id == self.root_span_id else parent_span_id or self.root_span_id
            self.events.emit(AgentEvent(
                run_id=context.run_id, session_id=context.session_id, name=name,
                payload=event_payload, span_id=span_id,
                parent_span_id=resolved_parent,
            ))
            return True
        except Exception:
            # 事件后端是旁路能力，不能让一次日志故障重复工具或模型调用。
            return False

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
        try:
            snapshot = self.context_service.build(ContextRequest(self.state.context.run_id,
                request.get('model',getattr(model,'model','')),request['instructions'],budget,items,
                request.get('tools',[]),phase))
        except Exception as error:
            self.emit("context.failed", {
                "phase": phase,
                "model": request.get("model", getattr(model, "model", "")),
                "error_type": type(error).__name__,
            })
            raise
        request = snapshot.request
        self.record({'type':'context_snapshot','snapshot_id':snapshot.snapshot_id,'phase':phase,
                     'estimated_input_tokens':snapshot.estimated_input_tokens,'counter':snapshot.counter,
                     'selected_ids':snapshot.selected_ids,'excluded':snapshot.excluded,
                     'compressed_ids':snapshot.compressed_ids})
        self.emit("context.snapshot", {
            "snapshot_id": snapshot.snapshot_id,
            "phase": phase,
            "estimated_input_tokens": snapshot.estimated_input_tokens,
            "original_input_tokens": snapshot.original_input_tokens,
            "counter": snapshot.counter,
            "selected_count": len(snapshot.selected_ids),
            "excluded_count": len(snapshot.excluded),
            "compressed_count": len(snapshot.compressed_ids),
            "selected_ids": snapshot.selected_ids,
            "excluded": snapshot.excluded,
            "compressed_ids": snapshot.compressed_ids,
            "request": snapshot.request,
        }, span_id=snapshot.snapshot_id)
        self.charge("model_call_count", "max_model_calls")
        self.record({"type": "model_request", "phase": self.state.status.value, "request": deepcopy(request)})
        span_id = new_span_id()
        model_name = request.get("model", getattr(model, "model", ""))
        self.emit("model.started", {
            "model": model_name,
            "phase": phase,
            "snapshot_id": snapshot.snapshot_id,
            "input_items": len(request.get("input", [])) if isinstance(request.get("input"), list) else None,
            "tools": len(request.get("tools", [])) if isinstance(request.get("tools"), list) else 0,
            "max_output_tokens": request.get("max_output_tokens"),
            "request": request,
        }, span_id=span_id, parent_span_id=snapshot.snapshot_id)
        started = perf_counter()
        try:
            response = model.respond(deepcopy(request))
        except Exception as error:
            self.emit("model.failed", {
                "model": model_name,
                "phase": phase,
                "snapshot_id": snapshot.snapshot_id,
                "elapsed_ms": (perf_counter() - started) * 1000,
                "error_type": type(error).__name__,
            }, span_id=span_id, parent_span_id=snapshot.snapshot_id)
            raise
        usage = response.usage if isinstance(getattr(response, "usage", None), dict) else {}
        if usage:
            self.record({"type": "model_usage", "phase": phase, "usage": deepcopy(usage)})
            if hasattr(self.context_service, "observe_usage"):
                self.context_service.observe_usage(snapshot.snapshot_id, usage)
        self.emit("model.completed", {
            "model": model_name,
            "phase": phase,
            "snapshot_id": snapshot.snapshot_id,
            "status": response.status,
            "success": response.status == "completed",
            "output_items": len(response.output),
            "text_length": len(response.text.encode("utf-8")) if isinstance(response.text, str) else 0,
            "elapsed_ms": (perf_counter() - started) * 1000,
            "usage": usage,
            "tool_call_ids": [item.get("call_id") for item in response.output
                              if isinstance(item, dict) and item.get("type") == "function_call"
                              and isinstance(item.get("call_id"), str)],
            "tool_names": [item.get("name") for item in response.output
                           if isinstance(item, dict) and item.get("type") == "function_call"
                           and isinstance(item.get("name"), str)],
            "output": response.output,
            "text": response.text,
        }, span_id=span_id, parent_span_id=snapshot.snapshot_id)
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
        spec = tools.find_spec(call.name) if hasattr(tools, "find_spec") else None
        self.charge("tool_call_count", "max_tool_calls")
        self.state.in_flight_tool = {
            "call_id": call.call_id,
            "name": call.name,
            "arguments": call.arguments,
            "permission": spec.permission if spec else "unknown",
            "idempotent": spec.idempotent if spec else False,
        }
        self.checkpoint()
        try:
            result = tools.execute(call, context)
            # 先保留已执行证据，后续记录失败时也不能重新调用带副作用的工具。
            self.state.executed_calls[call.call_id] = ExecutedTool(call.name, call.arguments, deepcopy(result))
            self.state.in_flight_tool = None
            self.record({"type": "executed_tool", **asdict(self.state.executed_calls[call.call_id])})
        except Exception:
            self.state.in_flight_tool = None
            self.checkpoint()
            raise
        self.check()
        return result

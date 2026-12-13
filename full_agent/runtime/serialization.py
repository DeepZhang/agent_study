"""AgentState 的显式 JSON 序列化；不接受 pickle 或任意类加载。"""

from typing import Any

from ..core.models import ExecutionContext, SourceRef
from ..planning_system.models import (
    CheckResult, ExecutedTool, Plan, PlanStep, StepAction, StepResult,
    StepStatus, TaskSpec, VerificationReport, VerificationStatus,
)
from ..tool_system.models import ToolResult
from .models import AgentState, RunStatus, StepAttempt


def _source(value: SourceRef) -> dict[str, Any]:
    return {"source_id": value.source_id, "kind": value.kind, "location": value.location}


def _source_from(data: dict[str, Any]) -> SourceRef:
    return SourceRef(**data)


def _tool_result(value: ToolResult) -> dict[str, Any]:
    return {
        "call_id": value.call_id,
        "success": value.success,
        "data": value.data,
        "error": value.error,
        "retryable": value.retryable,
        "elapsed_ms": value.elapsed_ms,
        "sources": [_source(item) for item in value.sources],
        "error_code": value.error_code,
    }


def _tool_result_from(data: dict[str, Any]) -> ToolResult:
    values = dict(data)
    values["sources"] = [_source_from(item) for item in values.get("sources", [])]
    return ToolResult(**values)


def _executed_tool(value: ExecutedTool) -> dict[str, Any]:
    return {
        "name": value.name,
        "arguments": value.arguments,
        "result": _tool_result(value.result),
    }


def _executed_tool_from(data: dict[str, Any]) -> ExecutedTool:
    return ExecutedTool(data["name"], data["arguments"], _tool_result_from(data["result"]))


def _step_result(value: StepResult) -> dict[str, Any]:
    return {
        "content": value.content,
        "action": value.action.value,
        "reason": value.reason,
        "invalidated_step_ids": list(value.invalidated_step_ids),
        "evidence": [_source(item) for item in value.evidence],
        "tool_results": [_executed_tool(item) for item in value.tool_results],
        "artifact_id": value.artifact_id,
    }


def _step_result_from(data: dict[str, Any]) -> StepResult:
    return StepResult(
        content=data["content"],
        action=StepAction(data.get("action", StepAction.VERIFY.value)),
        reason=data.get("reason", ""),
        invalidated_step_ids=list(data.get("invalidated_step_ids", [])),
        evidence=[_source_from(item) for item in data.get("evidence", [])],
        tool_results=[_executed_tool_from(item) for item in data.get("tool_results", [])],
        artifact_id=data["artifact_id"],
    )


def _check_result(value: CheckResult) -> dict[str, Any]:
    return {
        "check_id": value.check_id,
        "status": value.status.value,
        "detail": value.detail,
        "evidence": [_source(item) for item in value.evidence],
        "affected_step_ids": list(value.affected_step_ids),
    }


def _check_result_from(data: dict[str, Any]) -> CheckResult:
    return CheckResult(
        check_id=data["check_id"],
        status=VerificationStatus(data["status"]),
        detail=data["detail"],
        evidence=[_source_from(item) for item in data.get("evidence", [])],
        affected_step_ids=list(data.get("affected_step_ids", [])),
    )


def _verification(value: VerificationReport) -> dict[str, Any]:
    return {
        "scope": value.scope,
        "plan_revision": value.plan_revision,
        "checks": [_check_result(item) for item in value.checks],
        "step_id": value.step_id,
        "result_ids": dict(value.result_ids),
    }


def _verification_from(data: dict[str, Any]) -> VerificationReport:
    return VerificationReport(
        scope=data["scope"],
        plan_revision=data["plan_revision"],
        checks=[_check_result_from(item) for item in data.get("checks", [])],
        step_id=data.get("step_id"),
        result_ids=dict(data.get("result_ids", {})),
    )


def _plan_step(value: PlanStep) -> dict[str, Any]:
    return {
        "step_id": value.step_id,
        "objective": value.objective,
        "completion_criteria": list(value.completion_criteria),
        "depends_on": list(value.depends_on),
        "status": value.status.value,
        "results": [_source(item) for item in value.results],
        "expected_output": value.expected_output,
        "required_tools": list(value.required_tools),
    }


def _plan_step_from(data: dict[str, Any]) -> PlanStep:
    return PlanStep(
        step_id=data["step_id"],
        objective=data["objective"],
        completion_criteria=list(data.get("completion_criteria", [])),
        depends_on=list(data.get("depends_on", [])),
        status=StepStatus(data.get("status", StepStatus.PENDING.value)),
        results=[_source_from(item) for item in data.get("results", [])],
        expected_output=data.get("expected_output", ""),
        required_tools=list(data.get("required_tools", [])),
    )


def _plan(value: Plan) -> dict[str, Any]:
    return {
        "goal": value.goal,
        "constraints": list(value.constraints),
        "steps": [_plan_step(item) for item in value.steps],
        "revision": value.revision,
        "change_reason": value.change_reason,
    }


def _plan_from(data: dict[str, Any]) -> Plan:
    return Plan(
        goal=data["goal"],
        constraints=list(data.get("constraints", [])),
        steps=[_plan_step_from(item) for item in data.get("steps", [])],
        revision=data.get("revision", 1),
        change_reason=data.get("change_reason", "initial_plan"),
    )


def _attempt(value: StepAttempt) -> dict[str, Any]:
    return {
        "step_id": value.step_id,
        "plan_revision": value.plan_revision,
        "phase": value.phase,
        "result": _step_result(value.result),
        "verification": _verification(value.verification) if value.verification else None,
        "attempt_id": value.attempt_id,
    }


def _attempt_from(data: dict[str, Any]) -> StepAttempt:
    return StepAttempt(
        step_id=data["step_id"],
        plan_revision=data["plan_revision"],
        phase=data["phase"],
        result=_step_result_from(data["result"]),
        verification=_verification_from(data["verification"]) if data.get("verification") else None,
        attempt_id=data["attempt_id"],
    )


def state_to_dict(state: AgentState) -> dict[str, Any]:
    """转换为版本明确、可审计的纯 JSON 数据。"""
    return {
        "schema_version": 1,
        "context": {
            "user_id": state.context.user_id,
            "session_id": state.context.session_id,
            "run_id": state.context.run_id,
        },
        "task": {
            "goal": state.task.goal,
            "acceptance_checks": list(state.task.acceptance_checks),
            "constraints": list(state.task.constraints),
        },
        "status": state.status.value,
        "plan": _plan(state.plan) if state.plan else None,
        "plan_history": [_plan(item) for item in state.plan_history],
        "results": {key: _step_result(value) for key, value in state.results.items()},
        "attempts": [_attempt(item) for item in state.attempts],
        "task_reports": [_verification(item) for item in state.task_reports],
        "history": state.history,
        "artifacts": [_source(item) for item in state.artifacts],
        "round_count": state.round_count,
        "replan_count": state.replan_count,
        "tool_call_count": state.tool_call_count,
        "model_call_count": state.model_call_count,
        "fix_count": state.fix_count,
        "executed_calls": {key: _executed_tool(value) for key, value in state.executed_calls.items()},
        "transitions": list(state.transitions),
        "final_answer": state.final_answer,
        "stop_reason": state.stop_reason,
        "fixes": sorted(state.fixes),
        "feedbacks": {key: _verification(value) for key, value in state.feedbacks.items()},
        "failure_counts": dict(state.failure_counts),
        "skill_bindings": dict(state.skill_bindings),
        "in_flight_tool": state.in_flight_tool,
        "cancel_requested": state.cancel_requested,
        "cancel_reason": state.cancel_reason,
    }


def state_from_dict(data: dict[str, Any]) -> AgentState:
    """从受支持的 schema_version 重建状态。"""
    if data.get("schema_version") != 1:
        raise ValueError("不支持的 Runtime 状态版本")
    context = ExecutionContext(**data["context"])
    task_data = data["task"]
    task = TaskSpec(
        goal=task_data["goal"],
        acceptance_checks=tuple(task_data["acceptance_checks"]),
        constraints=tuple(task_data.get("constraints", [])),
    )
    return AgentState(
        context=context,
        task=task,
        status=RunStatus(data["status"]),
        plan=_plan_from(data["plan"]) if data.get("plan") else None,
        plan_history=[_plan_from(item) for item in data.get("plan_history", [])],
        results={key: _step_result_from(value) for key, value in data.get("results", {}).items()},
        attempts=[_attempt_from(item) for item in data.get("attempts", [])],
        task_reports=[_verification_from(item) for item in data.get("task_reports", [])],
        history=list(data.get("history", [])),
        artifacts=[_source_from(item) for item in data.get("artifacts", [])],
        round_count=data.get("round_count", 0),
        replan_count=data.get("replan_count", 0),
        tool_call_count=data.get("tool_call_count", 0),
        model_call_count=data.get("model_call_count", 0),
        fix_count=data.get("fix_count", 0),
        executed_calls={key: _executed_tool_from(value) for key, value in data.get("executed_calls", {}).items()},
        transitions=list(data.get("transitions", [])),
        final_answer=data.get("final_answer"),
        stop_reason=data.get("stop_reason"),
        fixes=set(data.get("fixes", [])),
        feedbacks={key: _verification_from(value) for key, value in data.get("feedbacks", {}).items()},
        failure_counts={key: int(value) for key, value in data.get("failure_counts", {}).items()},
        skill_bindings=dict(data.get("skill_bindings", {})),
        in_flight_tool=data.get("in_flight_tool"),
        cancel_requested=data.get("cancel_requested", False),
        cancel_reason=data.get("cancel_reason", ""),
    )

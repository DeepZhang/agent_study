"""单 Agent 的 Plan → Build → Verify → Fix 控制器。"""

from copy import deepcopy
from dataclasses import asdict, dataclass, field
import hashlib
import json
import logging
from typing import Protocol
from uuid import uuid4

from ..core.models import SourceRef
from ..config import ContextConfig
from ..context_system.errors import ContextOverflow
from ..context_system.factory import create_context_service
from ..context_system.service import ContextService
from ..memory_system.service import MemoryService
from ..observability.service import EventSink
from ..planning_system.errors import InvalidModelOutput, InvalidPlan, PlanningError
from ..planning_system.models import StepAction, StepResult, StepStatus, VerificationReport, VerificationStatus
from ..planning_system.service import PlanningService, VerificationService
from ..planning_system.validation import dependent_closure
from .checkpoints import InMemoryCheckpointStore
from .control import BudgetExceeded, RunCancelled, RunControl
from .execution import StepExecutionService
from .leases import LeaseGuard, NullLeaseGuard
from .models import AgentState, RunLimits, RunStatus, StepAttempt

logger = logging.getLogger(__name__)
TERMINAL = {
    RunStatus.COMPLETED, RunStatus.FAILED, RunStatus.EXHAUSTED,
    RunStatus.WAITING_USER, RunStatus.CANCELLED,
}


class CheckpointStore(Protocol):
    def save(self, state: AgentState) -> None: ...

    def load(self, run_id: str) -> AgentState: ...


@dataclass
class AgentServices:
    """入口组装依赖；上下文统一处理每轮模型请求，RAG 通过只读工具注入。"""

    planning: PlanningService
    execution: StepExecutionService
    verification: VerificationService
    checkpoints: CheckpointStore = field(default_factory=InMemoryCheckpointStore)
    memory: MemoryService | None = None
    memory_policy: object | None = None
    events: EventSink | None = None
    context: ContextService = field(default_factory=create_context_service)
    context_config: ContextConfig = field(default_factory=ContextConfig)
    lease_ttl_seconds: float = 60


class Agent:
    def __init__(self, services: AgentServices, limits: RunLimits | None = None):
        self.services = services
        self.limits = limits or RunLimits()
        if type(services.lease_ttl_seconds) not in (int, float) or services.lease_ttl_seconds <= 0:
            raise ValueError("执行租约 TTL 必须为正数")

    def _save(self, state, guard):
        guard.ensure()
        if state.plan is not None and state.plan_history:
            state.plan_history[-1] = deepcopy(state.plan)
        if self.services.memory is not None:
            working = self.services.memory.read_working(state.context.user_id, state.context.run_id)
            working.facts["runtime.progress"] = {
                "phase": state.status.value,
                "plan_revision": state.plan.revision if state.plan else None,
                "completed_steps": [s.step_id for s in state.plan.steps if s.status == StepStatus.COMPLETED] if state.plan else [],
                "stop_reason": state.stop_reason,
            }
            self.services.memory.save_working(state.context.user_id, working)
        if guard.owner_id is not None and hasattr(self.services.checkpoints, "save_checked"):
            self.services.checkpoints.save_checked(state, guard.owner_id)
        else:
            self.services.checkpoints.save(state)
        guard.ensure()

    def _transition(self, state, status, control):
        control.check()
        state.status = status
        state.transitions.append(status.value)
        control.record({"type": "agent_phase", "phase": status.value,
                        "plan_revision": state.plan.revision if state.plan else None})
        emitted = control.emit("agent.phase", {
            "phase": status.value,
            "plan_revision": state.plan.revision if state.plan else None,
        })
        if not emitted and self.services.events is not None:
            logger.warning("阶段事件记录失败；未重放任务操作")

    def _finish(self, state, status, reason, control):
        state.status, state.stop_reason = status, reason
        state.transitions.append(status.value)
        if status != RunStatus.COMPLETED:
            state.final_answer = None
        try:
            control.record({"type": "agent_stopped", "status": status.value, "reason": reason})
        except Exception:
            state.status, state.stop_reason, state.final_answer = RunStatus.FAILED, "state_persistence_failed", None
        control.emit("agent.finished", {
            "status": state.status.value,
            "reason": state.stop_reason,
            "model_calls": state.model_call_count,
            "tool_calls": state.tool_call_count,
            "fixes": state.fix_count,
            "replans": state.replan_count,
            "elapsed_ms": (control.clock() - control.started_at) * 1000,
        }, span_id=control.root_span_id)
        return state

    def _replan(self, state, control, feedback, invalidated=()):
        control.charge("replan_count", "max_replans")
        self._transition(state, RunStatus.REPLANNING, control)
        adapter = getattr(self.services.execution, "result_context_adapter", asdict)
        latest = asdict(state.attempts[-1]) if state.attempts else None
        if latest is not None:
            latest["result"] = adapter(state.attempts[-1].result)
        feedback = {**deepcopy(feedback),
                    "verified_results": {key: adapter(value) for key, value in state.results.items()},
                    "latest_attempt": latest}
        revised = self.services.planning.revise_plan(
            state.task, state.plan, feedback, self.services.execution.capabilities(),
            self.services.verification.list_definitions(), invalidated_step_ids=invalidated, control=control)
        state.plan = revised
        state.plan_history.append(deepcopy(revised))
        reusable = {s.step_id for s in revised.steps if s.status == StepStatus.COMPLETED}
        state.results = {key: value for key, value in state.results.items() if key in reusable}
        control.record({"type": "agent_plan", "plan": asdict(revised)})
        control.emit("plan.replanned", {
            "revision": revised.revision,
            "change_reason": revised.change_reason,
            "step_ids": [step.step_id for step in revised.steps],
            "invalidated_step_ids": list(invalidated),
        })

    def _invalidate(self, state, ids):
        affected = dependent_closure(state.plan, set(ids))
        for step in state.plan.steps:
            if step.step_id in affected:
                step.status, step.results = StepStatus.PENDING, []
                state.results.pop(step.step_id, None)
        return affected

    @staticmethod
    def _check_report(report, plan, required, result_ids, step_id=None):
        if (not isinstance(report, VerificationReport) or report.plan_revision != plan.revision
                or report.scope != ("step" if step_id else "task") or report.step_id != step_id
                or report.result_ids != result_ids
                or [c.check_id for c in report.checks] != list(required)
                or not report.checks
                or any(not isinstance(c.status, VerificationStatus) for c in report.checks)):
            raise PlanningError("验收报告与当前计划、产物或验收规则不匹配")

    def _verify_step(self, state, step, result, control):
        control.check()
        control.step_id = step.step_id
        latest = next((attempt for attempt in reversed(state.attempts)
                       if attempt.step_id == step.step_id), None)
        control.attempt_id = latest.attempt_id if latest else None
        report = self.services.verification.verify_step(
            state.task, deepcopy(state.plan), deepcopy(step), deepcopy(result), deepcopy(state.results))
        control.check()
        self._check_report(report, state.plan, step.completion_criteria, {step.step_id: result.artifact_id}, step.step_id)
        control.record({"type": "verification_report", "report": asdict(report)})
        control.emit("verification.completed", {
            "scope": report.scope,
            "step_id": report.step_id,
            "plan_revision": report.plan_revision,
            "passed": report.passed,
            "unverifiable": report.unverifiable,
            "checks": [{"check_id": check.check_id, "status": check.status.value}
                        for check in report.checks],
        })
        return report

    @staticmethod
    def _remember_failure(state, report, result=None):
        # 不包含调用ID、耗时、计划版本等每次都会变化的字段，识别无进展的相同失败。
        data = {"scope": report.scope, "step_id": report.step_id,
                "checks": [(c.check_id, c.status.value, c.detail) for c in report.checks if c.status != VerificationStatus.PASSED],
                "content": result.content if result else None}
        key = hashlib.sha256(json.dumps(data, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
        state.failure_counts[key] = state.failure_counts.get(key, 0) + 1
        return state.failure_counts[key]

    def _acquire_guard(self, run_id: str):
        store = self.services.checkpoints
        if all(hasattr(store, name) for name in ("acquire_lease", "renew_lease", "release_lease")):
            return LeaseGuard(store, run_id, self.services.lease_ttl_seconds)
        return NullLeaseGuard()

    def _cancel_check(self, run_id: str):
        store = self.services.checkpoints
        if hasattr(store, "is_cancel_requested"):
            return lambda: (
                (store.cancel_reason(run_id) if hasattr(store, "cancel_reason") else "cancel_requested")
                if store.is_cancel_requested(run_id) else None
            )
        return None

    def run(self, state: AgentState) -> AgentState:
        """启动一个干净任务；同一终态重复调用不会重放。"""
        if state.status in TERMINAL:
            return state
        guard = self._acquire_guard(state.context.run_id)
        try:
            return self._run(state, new_run=True, guard=guard)
        finally:
            guard.close()

    def resume(self, run_id: str) -> AgentState:
        """从持久化检查点恢复；非幂等副作用结果不明时安全失败。"""
        guard = self._acquire_guard(run_id)
        try:
            state = self.services.checkpoints.load(run_id)
            if state.status in TERMINAL:
                return state
            return self._run(state, new_run=False, guard=guard)
        finally:
            guard.close()

    def cancel(self, run_id: str, reason: str = "cancel_requested") -> None:
        """协作式取消；运行中的控制器在下一次操作边界停止。"""
        if not isinstance(reason, str) or not reason.strip() or len(reason) > 200:
            raise ValueError("取消原因必须是 1～200 字符")
        store = self.services.checkpoints
        if hasattr(store, "request_cancel"):
            store.request_cancel(run_id, reason)
            return
        state = store.load(run_id)
        if state.status not in TERMINAL:
            state.cancel_requested, state.cancel_reason = True, reason
            store.save(state)

    @staticmethod
    def _validate_recovery_state(state: AgentState) -> None:
        if not state.context.run_id or not state.context.user_id or not state.context.session_id:
            raise ValueError("恢复状态缺少可信执行上下文")
        if state.plan is not None and not state.plan.steps:
            raise ValueError("恢复状态包含空计划")
        if state.plan is not None:
            step_ids = {step.step_id for step in state.plan.steps}
            if len(step_ids) != len(state.plan.steps):
                raise ValueError("恢复计划包含重复步骤")
            for step in state.plan.steps:
                if not set(step.depends_on) <= step_ids:
                    raise ValueError("恢复计划依赖不存在")
                if step.status == StepStatus.COMPLETED and step.step_id not in state.results:
                    raise ValueError("恢复状态缺少已完成步骤的验收产物")
        if state.plan_history and state.plan is not None:
            latest = state.plan_history[-1]
            if latest.revision != state.plan.revision or latest.goal != state.plan.goal:
                raise ValueError("恢复状态中的当前计划与历史末项不一致")

    @staticmethod
    def _normalize_recovery_state(state: AgentState) -> None:
        """回到最近安全操作边界；已完成与已验证结果保持不变。"""
        for step in state.plan.steps if state.plan else []:
            if step.status in (StepStatus.RUNNING, StepStatus.AWAITING_VERIFICATION):
                step.status = StepStatus.PENDING
        state.status = RunStatus.RUNNING if state.plan else RunStatus.PLANNING

    def _run(self, state: AgentState, *, new_run: bool, guard) -> AgentState:
        if state.status in TERMINAL:
            return state
        if new_run and (state.status != RunStatus.CREATED or state.plan is not None or state.results or state.attempts
                or state.history or state.executed_calls or state.plan_history or state.round_count
                or state.model_call_count or state.tool_call_count or state.replan_count or state.fix_count
                or state.artifacts or state.task_reports or state.transitions
                or state.final_answer is not None or state.stop_reason is not None
                or state.skill_bindings):
            raise ValueError("run() 只接受干净的新任务状态；恢复请使用 resume()")
        if not new_run:
            self._validate_recovery_state(state)
        control = RunControl(state, self.limits, self.services.memory,
            context_service=self.services.context, context_config=self.services.context_config,
            events=self.services.events, persist=lambda: self._save(state, guard),
            lease_check=guard.ensure, cancel_check=self._cancel_check(state.context.run_id))
        if (self.services.memory_policy is not None
                and hasattr(self.services.execution, "set_memory_context_provider")):
            self.services.execution.set_memory_context_provider(self.services.memory_policy)
        control.emit("agent.resumed" if not new_run else "agent.started", {
            "goal": state.task.goal,
            "acceptance_checks": list(state.task.acceptance_checks),
            "limits": asdict(self.limits),
        }, span_id=control.root_span_id)
        try:
            if self.services.memory is not None:
                ctx = state.context
                self.services.memory.open_session(ctx.user_id, ctx.session_id)
                self.services.memory.start_run(ctx.user_id, ctx.session_id, ctx.run_id)
            if not new_run and state.in_flight_tool is not None:
                if not state.in_flight_tool.get("idempotent", False):
                    return self._finish(state, RunStatus.FAILED, "side_effect_uncertain", control)
                cutoff = {"type": "agent_recovery", "reason": "retry_idempotent_in_flight_tool",
                          "tool": state.in_flight_tool}
                control.record(cutoff)
                state.in_flight_tool = None
                self._save(state, guard)
            if not new_run:
                self._normalize_recovery_state(state)
            definitions = self.services.verification.list_definitions()
            available = {c.check_id for c in definitions if c.scope in ("task", "both")}
            if not set(state.task.acceptance_checks) <= available:
                raise InvalidPlan("任务必须使用已注册的整体验收规则")
            if state.plan is None:
                self._transition(state, RunStatus.PLANNING, control)
                state.plan = self.services.planning.create_plan(
                    state.task, self.services.execution.capabilities(), definitions, control=control)
                state.plan_history.append(deepcopy(state.plan))
                control.record({"type": "agent_plan", "plan": asdict(state.plan)})
                control.emit("plan.created", {
                    "revision": state.plan.revision,
                    "step_ids": [step.step_id for step in state.plan.steps],
                })
            while True:
                control.check()
                step = self.services.planning.next_step(state.plan)
                if step is None:
                    if not all(s.status == StepStatus.COMPLETED for s in state.plan.steps):
                        raise InvalidPlan("没有就绪步骤，但任务尚未全部通过验收")
                    self._transition(state, RunStatus.VERIFYING, control)
                    # 完成前重新检查已保存产物，防止后续步骤破坏先前已经通过的结果。
                    stale = []
                    for completed in state.plan.steps:
                        report = self._verify_step(state, completed, state.results[completed.step_id], control)
                        if report.unverifiable:
                            return self._finish(state, RunStatus.FAILED, "verification_unavailable", control)
                        if not report.passed:
                            stale.append(completed.step_id)
                            state.feedbacks[completed.step_id] = report
                    if stale:
                        self._invalidate(state, stale)
                        state.fixes.update(stale)
                        continue
                    control.step_id = None
                    control.attempt_id = None
                    report = self.services.verification.verify_task(state.task, deepcopy(state.plan), deepcopy(state.results))
                    control.check()
                    self._check_report(report, state.plan, state.task.acceptance_checks,
                                       {key: value.artifact_id for key, value in state.results.items()})
                    state.task_reports.append(report)
                    control.record({"type": "verification_report", "report": asdict(report)})
                    control.emit("verification.completed", {
                        "scope": report.scope,
                        "step_id": report.step_id,
                        "plan_revision": report.plan_revision,
                        "passed": report.passed,
                        "unverifiable": report.unverifiable,
                        "checks": [{"check_id": check.check_id, "status": check.status.value}
                                    for check in report.checks],
                    })
                    if report.unverifiable:
                        return self._finish(state, RunStatus.FAILED, "verification_unavailable", control)
                    if report.passed:
                        leaves = {s.step_id for s in state.plan.steps} - {d for s in state.plan.steps for d in s.depends_on}
                        state.final_answer = "\n\n".join(state.results[s.step_id].content for s in state.plan.steps if s.step_id in leaves)
                        return self._finish(state, RunStatus.COMPLETED, "all_checks_passed", control)
                    if self._remember_failure(state, report) >= self.limits.max_same_failure:
                        raise BudgetExceeded("repeated_failure")
                    affected = {key for c in report.checks if c.status != VerificationStatus.PASSED for key in c.affected_step_ids}
                    if affected:
                        self._invalidate(state, affected)
                        state.fixes.update(affected)
                        state.feedbacks.update({key: report for key in affected})
                    else:
                        self._replan(state, control, {"reason": "task_verification_failed", "report": asdict(report)})
                        state.fixes.clear()
                        state.feedbacks.clear()
                    continue
                phase = "fix" if step.step_id in state.fixes else "build"
                control.charge("round_count", "max_rounds")
                if phase == "fix":
                    control.charge("fix_count", "max_fixes")
                control.step_id = step.step_id
                control.attempt_id = str(uuid4())
                step.status = StepStatus.RUNNING
                self._transition(state, RunStatus.FIXING if phase == "fix" else RunStatus.RUNNING, control)
                control.emit("step.started", {
                    "step_id": step.step_id,
                    "attempt_id": control.attempt_id,
                    "phase": phase,
                    "plan_revision": state.plan.revision,
                    "required_tools": list(step.required_tools),
                })
                previous = (next((a.result for a in reversed(state.attempts) if a.step_id == step.step_id), None)
                            if phase == "fix" else None)
                result = self.services.execution.execute(
                    state.task, deepcopy(state.plan), deepcopy(step), deepcopy(state.results), phase=phase,
                    feedback=deepcopy(state.feedbacks.get(step.step_id)), previous_attempt=deepcopy(previous),
                    context=state.context, control=control)
                control.check()
                if (not isinstance(result, StepResult) or not isinstance(result.action, StepAction)
                        or not isinstance(result.content, str)):
                    raise InvalidModelOutput("步骤执行器未返回有效候选产物")
                result.artifact_id = str(uuid4())
                result.evidence.append(SourceRef(result.artifact_id, "step_output"))
                attempt = StepAttempt(step.step_id, state.plan.revision, phase, deepcopy(result),
                                      attempt_id=control.attempt_id)
                state.attempts.append(attempt)
                state.artifacts.extend(deepcopy(result.evidence))
                control.record({"type": "step_candidate", "step_id": step.step_id,
                                "plan_revision": state.plan.revision, "phase": phase, "result": asdict(result)})
                if result.action == StepAction.WAITING_USER:
                    control.emit("step.completed", {
                        "step_id": step.step_id, "attempt_id": attempt.attempt_id,
                        "action": result.action.value, "artifact_id": result.artifact_id,
                    })
                    return self._finish(state, RunStatus.WAITING_USER, result.reason or "user_input_required", control)
                if result.action == StepAction.REPLAN:
                    control.emit("step.completed", {
                        "step_id": step.step_id, "attempt_id": attempt.attempt_id,
                        "action": result.action.value, "artifact_id": result.artifact_id,
                    })
                    self._replan(state, control, {"reason": result.reason, "step_id": step.step_id}, result.invalidated_step_ids)
                    state.fixes.clear()
                    state.feedbacks.clear()
                    continue
                step.status = StepStatus.AWAITING_VERIFICATION
                self._transition(state, RunStatus.VERIFYING, control)
                report = self._verify_step(state, step, result, control)
                attempt.verification = report
                control.emit("step.completed", {
                    "step_id": step.step_id,
                    "attempt_id": attempt.attempt_id,
                    "phase": phase,
                    "artifact_id": result.artifact_id,
                    "verification_passed": report.passed,
                    "action": "verified" if report.passed else "repair_required",
                })
                if report.unverifiable:
                    step.status = StepStatus.FAILED
                    return self._finish(state, RunStatus.FAILED, "verification_unavailable", control)
                if report.passed:
                    step.status, step.results = StepStatus.COMPLETED, deepcopy(result.evidence)
                    state.results[step.step_id] = deepcopy(result)
                    state.fixes.discard(step.step_id)
                    state.feedbacks.pop(step.step_id, None)
                    if self.services.memory_policy is not None:
                        try:
                            memory_report = self.services.memory_policy.after_verified_step(
                                state.context, state.task, step, result, report
                            )
                            control.record({
                                "type": "memory_post_step",
                                "step_id": step.step_id,
                                "remembered": [record.memory_id for record in memory_report.remembered],
                                "skipped": list(memory_report.skipped),
                                "conflicts": list(memory_report.conflicts),
                            })
                            control.emit("memory.post_step", {
                                "step_id": step.step_id,
                                "remembered_count": len(memory_report.remembered),
                                "conflict_count": len(memory_report.conflicts),
                            })
                        except Exception as error:
                            # 记忆后处理失败不能伪造业务验收，也不能回滚已验证产物。
                            control.emit("memory.post_step_failed", {
                                "step_id": step.step_id,
                                "error_type": type(error).__name__,
                            })
                else:
                    step.status = StepStatus.FAILED
                    if self._remember_failure(state, report, result) >= self.limits.max_same_failure:
                        raise BudgetExceeded("repeated_failure")
                    affected = {step.step_id} | {key for c in report.checks
                        if c.status != VerificationStatus.PASSED for key in c.affected_step_ids}
                    self._invalidate(state, affected)
                    state.fixes.update(affected)
                    state.feedbacks.update({key: report for key in affected})
                self._save(state, guard)
        except ContextOverflow:
            return self._finish(state, RunStatus.EXHAUSTED, "context_budget", control)
        except BudgetExceeded as error:
            return self._finish(state, RunStatus.EXHAUSTED, str(error), control)
        except RunCancelled as error:
            return self._finish(state, RunStatus.CANCELLED, str(error), control)
        except PlanningError as error:
            return self._finish(state, RunStatus.FAILED, str(error), control)
        except Exception:
            return self._finish(state, RunStatus.FAILED, "execution_or_persistence_error", control)

from copy import deepcopy
from dataclasses import replace
import json
import importlib.util
from pathlib import Path
from tempfile import TemporaryDirectory
import time
from threading import Event
from types import SimpleNamespace
import unittest
from uuid import uuid4

from full_agent.config import MemoryConfig, ModelConfig
from full_agent.core.models import ExecutionContext, SourceRef
from full_agent.llm.client import ModelResponse
from full_agent.llm.responses import ResponsesModelClient
from full_agent.memory_system.factory import create_memory_service
from full_agent.planning_system.__main__ import DemonstrationModel, create_example_verifier, text_response
from full_agent.planning_system.factory import create_planning_service
from full_agent.planning_system.manager import PlanningManager
from full_agent.planning_system.models import (CheckDefinition, CheckResult, StepAction, StepResult,
    ExecutedTool, StepStatus, TaskSpec, VerificationReport, VerificationStatus)
from full_agent.planning_system.verification import VerificationRegistry
from full_agent.runtime.agent import Agent, AgentServices
from full_agent.runtime.control import BudgetExceeded, RunControl
from full_agent.runtime.execution import ModelStepExecutor
from full_agent.runtime.models import AgentState, RunLimits, RunStatus
from full_agent.runtime.leases import RuntimeLeaseUnavailable
from full_agent.runtime.sqlite_store import SQLiteCheckpointStore
from full_agent.runtime.tasks import BackgroundTaskService
from full_agent.tool_system.builtin.calculator import CALCULATOR_SPEC, calculate
from full_agent.tool_system.executor import ToolExecutor
from full_agent.tool_system.models import ToolCall, ToolSpec
from full_agent.tool_system.models import ToolResult
from full_agent.tool_system.policy import ToolPolicy
from full_agent.tests.test_planning_system import FixedGenerator


def plan_data(two=False):
    steps = [{"step_id": "a", "objective": "produce a", "expected_output": "ok",
              "completion_criteria": ["step_ok"], "depends_on": [], "required_tools": []}]
    if two:
        steps.append({"step_id": "b", "objective": "produce b", "expected_output": "ok",
                      "completion_criteria": ["step_ok"], "depends_on": ["a"], "required_tools": []})
    return {"steps": steps}


def state_for(task=None):
    return AgentState(ExecutionContext("user", str(uuid4()), str(uuid4())), task or TaskSpec("produce ok", ("task_ok",)))


def registry_for(step_check=None, task_check=None):
    registry = VerificationRegistry()
    def check_step(ctx):
        return CheckResult("step_ok", VerificationStatus.PASSED if ctx.candidate.content == "ok"
                           else VerificationStatus.FAILED, "output must equal ok")
    def check_task(ctx):
        passed = bool(ctx.results) and all(r.content == "ok" for r in ctx.results.values())
        return CheckResult("task_ok", VerificationStatus.PASSED if passed else VerificationStatus.FAILED, "whole task")
    registry.register(CheckDefinition("step_ok", "output equals ok"), step_check or check_step)
    registry.register(CheckDefinition("task_ok", "all outputs equal ok", "task"), task_check or check_task)
    return registry


class FunctionExecutor:
    """注入执行策略以独立测试状态机；真实模型工具链另有完整集成用例。"""
    def __init__(self, handler=None):
        self.handler = handler or (lambda step, **kwargs: StepResult("ok"))
        self.calls = []

    def capabilities(self):
        return []

    def execute(self, task, plan, step, results, **kwargs):
        self.calls.append((step.step_id, kwargs["phase"], plan.revision))
        return self.handler(step, results=results, **kwargs)


class QueueModel:
    def __init__(self, *responses):
        self.responses, self.requests = list(responses), []

    def respond(self, request):
        self.requests.append(deepcopy(request))
        return self.responses.pop(0)


def candidate(content="ok", **extra):
    return text_response({"action": "verify", "content": content, "reason": "", "invalidated_step_ids": [], **extra})


class RuntimeTest(unittest.TestCase):
    def build(self, *, data=None, executor=None, verifier=None, limits=None, generator=None):
        executor = executor or FunctionExecutor()
        services = AgentServices(PlanningManager(generator or FixedGenerator(data or plan_data())),
                                 executor, verifier or registry_for())
        return state_for(), Agent(services, limits), executor

    def test_success_requires_step_and_task_verification_and_saves_snapshot(self):
        state, agent, executor = self.build()
        agent.run(state)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual(state.final_answer, "ok")
        self.assertEqual(state.plan.steps[0].status, StepStatus.COMPLETED)
        self.assertTrue(state.attempts[0].verification.passed)
        self.assertTrue(state.task_reports[-1].passed)
        self.assertIn("verifying", state.transitions)
        saved = agent.services.checkpoints.load(state.context.run_id)
        saved.plan.goal = "mutated copy"
        self.assertEqual(agent.services.checkpoints.load(state.context.run_id).plan.goal, state.goal)
        agent.run(state)
        self.assertEqual(len(executor.calls), 1)

    def test_failed_step_is_fixed_with_previous_artifact_and_failure_report(self):
        received = []
        def work(step, **kwargs):
            received.append(kwargs)
            return StepResult("bad" if kwargs["phase"] == "build" else "ok")
        state, agent, executor = self.build(executor=FunctionExecutor(work))
        agent.run(state)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual([phase for _, phase, _ in executor.calls], ["build", "fix"])
        self.assertEqual(received[1]["previous_attempt"].content, "bad")
        self.assertFalse(received[1]["feedback"].passed)
        self.assertNotEqual(state.attempts[0].result.artifact_id, state.attempts[1].result.artifact_id)
        self.assertEqual(state.fix_count, 1)

    def test_global_failure_repairs_target_and_rebuilds_dependents(self):
        seen = {"a": 0, "b": 0}
        def work(step, **kwargs):
            seen[step.step_id] += 1
            return StepResult("bad" if step.step_id == "a" and seen["a"] == 1 else "ok")
        def root(ctx):
            good = ctx.results["a"].content == "ok"
            return CheckResult("task_ok", VerificationStatus.PASSED if good else VerificationStatus.FAILED,
                               "a must be correct", affected_step_ids=[] if good else ["a"])
        verifier = registry_for(step_check=lambda ctx: CheckResult("step_ok", VerificationStatus.PASSED, "local check"), task_check=root)
        state, agent, executor = self.build(data=plan_data(True), executor=FunctionExecutor(work), verifier=verifier)
        agent.run(state)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual(executor.calls, [("a", "build", 1), ("b", "build", 1), ("a", "fix", 1), ("b", "build", 1)])
        self.assertFalse(state.task_reports[0].passed)
        self.assertTrue(state.task_reports[-1].passed)

    def test_final_verification_detects_later_step_breaking_an_earlier_file(self):
        with TemporaryDirectory() as directory:
            artifact = Path(directory)/"artifact.txt"
            times = {"b": 0}
            def work(step, **kwargs):
                if step.step_id == "a":
                    artifact.write_text("ok")
                else:
                    times["b"] += 1
                    if times["b"] == 1:
                        artifact.write_text("broken by downstream step")
                return StepResult("ok")
            def verify(ctx):
                ok = ctx.step.step_id != "a" or artifact.read_text() == "ok"
                return CheckResult("step_ok", VerificationStatus.PASSED if ok else VerificationStatus.FAILED,
                                   "file still contains expected content")
            state, agent, executor = self.build(data=plan_data(True), executor=FunctionExecutor(work),
                                              verifier=registry_for(step_check=verify))
            agent.run(state)
            self.assertEqual(state.status, RunStatus.COMPLETED)
            self.assertEqual(artifact.read_text(), "ok")
            self.assertEqual(len(executor.calls), 4)

    def test_replanning_reuses_valid_results_but_honors_explicit_invalidation(self):
        for invalidate in ([], ["a"]):
            visited = {"b": 0}
            def work(step, **kwargs):
                if step.step_id == "b":
                    visited["b"] += 1
                    if visited["b"] == 1:
                        return StepResult("", StepAction.REPLAN, "new facts", invalidate)
                return StepResult("ok")
            new = plan_data(True)
            new["steps"][1]["objective"] = "updated remaining work"
            state, agent, executor = self.build(executor=FunctionExecutor(work),
                generator=FixedGenerator(plan_data(True), new))
            agent.run(state)
            self.assertEqual(state.status, RunStatus.COMPLETED)
            self.assertEqual([p.revision for p in state.plan_history], [1, 2])
            self.assertEqual(sum(s == "a" for s, _, _ in executor.calls), 2 if invalidate else 1)
            self.assertEqual(state.replan_count, 1)
            feedback = agent.services.planning.generator.calls[-1]["feedback"]
            self.assertEqual(feedback["verified_results"]["a"]["content"], "ok")
            self.assertEqual(feedback["latest_attempt"]["step_id"], "b")

    def test_global_checks_cannot_be_removed_by_a_new_plan(self):
        def root(ctx):
            return CheckResult("task_ok", VerificationStatus.FAILED, "original user requirement still missing")
        state, agent, _ = self.build(verifier=registry_for(task_check=root),
                                    generator=FixedGenerator(plan_data(), plan_data()),
                                    limits=RunLimits(max_replans=1, max_same_failure=10))
        agent.run(state)
        self.assertEqual(state.status, RunStatus.EXHAUSTED)
        self.assertEqual(state.stop_reason, "max_replans")
        self.assertIsNone(state.final_answer)
        self.assertTrue(all(not r.passed for r in state.task_reports))

    def test_step_verification_can_invalidate_an_incorrect_upstream_result(self):
        def work(step, **kwargs):
            return StepResult("bad" if step.step_id == "a" and kwargs["phase"] == "build" else "ok")
        def check(ctx):
            passed = ctx.step.step_id == "a" or ctx.results["a"].content == "ok"
            return CheckResult("step_ok", VerificationStatus.PASSED if passed else VerificationStatus.FAILED,
                               "upstream result must be corrected", affected_step_ids=[] if passed else ["a"])
        state, agent, executor = self.build(data=plan_data(True), executor=FunctionExecutor(work),
                                          verifier=registry_for(step_check=check))
        agent.run(state)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual(executor.calls, [("a", "build", 1), ("b", "build", 1), ("a", "fix", 1), ("b", "fix", 1)])

    def test_unknown_evidence_never_counts_as_passed(self):
        def missing(ctx):
            raise RuntimeError("test infrastructure unavailable")
        state, agent, _ = self.build(verifier=registry_for(step_check=missing))
        agent.run(state)
        self.assertEqual(state.status, RunStatus.FAILED)
        self.assertEqual(state.stop_reason, "verification_unavailable")
        self.assertEqual(state.fix_count, 0)
        self.assertIsNone(state.final_answer)

    def test_stale_verification_report_cannot_approve_new_artifacts(self):
        class StaleRegistry(VerificationRegistry):
            def verify_step(inner, *args):
                report = super().verify_step(*args)
                report.result_ids = {"a": "old-artifact"}
                return report
        verifier = StaleRegistry()
        for definition in registry_for().list_definitions():
            verifier.register(definition, lambda ctx, key=definition.check_id: CheckResult(key, VerificationStatus.PASSED, "ok"))
        state, agent, _ = self.build(verifier=verifier)
        agent.run(state)
        self.assertEqual(state.status, RunStatus.FAILED)
        self.assertIsNone(state.final_answer)

    def test_repair_round_replan_and_repeated_failure_limits(self):
        cases = [
            (RunLimits(max_fixes=0), FunctionExecutor(lambda step, **kw: StepResult("bad")), "max_fixes", plan_data()),
            (RunLimits(max_rounds=1), FunctionExecutor(), "max_rounds", plan_data(True)),
            (RunLimits(max_replans=0), FunctionExecutor(lambda step, **kw: StepResult("", StepAction.REPLAN, "change")), "max_replans", plan_data()),
            (RunLimits(max_same_failure=2), FunctionExecutor(lambda step, **kw: StepResult("same failure")), "repeated_failure", plan_data()),
        ]
        for limits, executor, reason, data in cases:
            state, agent, _ = self.build(executor=executor, limits=limits, data=data)
            agent.run(state)
            self.assertEqual(state.status, RunStatus.EXHAUSTED)
            self.assertEqual(state.stop_reason, reason)
            self.assertIsNone(state.final_answer)
        # 不同步骤各自出现一次同类错误，应能分别修复，不能合并为同一步的死循环。
        data = plan_data(True)
        third = deepcopy(data["steps"][1])
        third.update(step_id="c", objective="produce c", depends_on=["b"])
        data["steps"].append(third)
        state, agent, _ = self.build(data=data, executor=FunctionExecutor(
            lambda step, **kw: StepResult("bad" if kw["phase"] == "build" else "ok")))
        agent.run(state)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        self.assertEqual(state.fix_count, 3)

    def test_wall_clock_limit_is_checked_after_an_operation(self):
        def slow(step, **kwargs):
            time.sleep(0.03)
            return StepResult("ok")
        state, agent, _ = self.build(executor=FunctionExecutor(slow), limits=RunLimits(max_seconds=0.02))
        agent.run(state)
        self.assertEqual(state.status, RunStatus.EXHAUSTED)
        self.assertEqual(state.stop_reason, "max_seconds")

    def test_waiting_user_and_in_progress_states_are_not_replayed(self):
        state, agent, executor = self.build(executor=FunctionExecutor(
            lambda step, **kw: StepResult("", StepAction.WAITING_USER, "need a required input")))
        agent.run(state)
        self.assertEqual(state.status, RunStatus.WAITING_USER)
        agent.run(state)
        self.assertEqual(len(executor.calls), 1)
        partial = state_for()
        partial.status = RunStatus.RUNNING
        with self.assertRaises(ValueError):
            agent.run(partial)

    def test_invalid_plan_never_executes_steps(self):
        data = plan_data()
        data["steps"][0]["depends_on"] = ["unknown"]
        state, agent, executor = self.build(data=data)
        agent.run(state)
        self.assertEqual(state.status, RunStatus.FAILED)
        self.assertEqual(executor.calls, [])

    def test_no_ready_step_is_not_interpreted_as_task_complete(self):
        state, agent, executor = self.build()
        agent.services.planning.next_step = lambda plan: None
        agent.run(state)
        self.assertEqual(state.status, RunStatus.FAILED)
        self.assertIsNone(state.final_answer)
        self.assertEqual(executor.calls, [])

    def test_limits_reject_negative_nonfinite_or_boolean_values(self):
        for options in ({"max_fixes": -1}, {"max_model_calls": True}, {"max_rounds": 0},
                        {"max_seconds": float("inf")}, {"max_seconds": True}):
            with self.assertRaises(ValueError):
                RunLimits(**options)


class ModelExecutionTest(unittest.TestCase):
    def calculator(self):
        tool = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"calculate"})))
        tool.register(CALCULATOR_SPEC, calculate)
        return tool

    def run_model(self, model, *, limits=None, verifier=None, tools=None):
        data = plan_data()
        data["steps"][0]["required_tools"] = ["calculate"]
        services = AgentServices(PlanningManager(FixedGenerator(data)), ModelStepExecutor(model, tools or self.calculator()),
                                 verifier or registry_for())
        state = state_for()
        Agent(services, limits).run(state)
        return state

    def test_native_reasoning_and_all_tool_calls_are_returned_with_call_ids(self):
        calls = [{"type": "function_call", "name": "calculate", "call_id": key,
                  "arguments": json.dumps({"operation": "add", "a": n, "b": 1})}
                 for key, n in (("c1", 1), ("c2", 2))]
        reasoning = {"type": "reasoning", "id": "r1", "encrypted_content": "opaque"}
        model = QueueModel(ModelResponse("completed", [reasoning, *calls]), candidate())
        state = self.run_model(model)
        self.assertEqual(state.status, RunStatus.COMPLETED)
        second = model.requests[1]["input"]
        self.assertIn(reasoning, second)
        outputs = [i for i in second if i.get("type") == "function_call_output"]
        self.assertEqual([i["call_id"] for i in outputs], ["c1", "c2"])
        self.assertEqual([json.loads(i["output"])["data"]["result"] for i in outputs], [2, 3])
        self.assertEqual(state.tool_call_count, 2)

    def test_global_model_and_tool_budgets_are_charged_before_calls(self):
        call = {"type": "function_call", "name": "calculate", "call_id": "c1",
                "arguments": '{"operation":"add","a":1,"b":2}'}
        for limits, reason, expected_tools in ((RunLimits(max_model_calls=0), "max_model_calls", 0),
                (RunLimits(max_tool_calls=0), "max_tool_calls", 0),
                (RunLimits(max_model_calls=1), "max_model_calls", 1)):
            model = QueueModel(ModelResponse("completed", [call]), candidate())
            state = self.run_model(model, limits=limits)
            self.assertEqual(state.status, RunStatus.EXHAUSTED)
            self.assertEqual(state.stop_reason, reason)
            self.assertEqual(state.tool_call_count, expected_tools)

    def test_incomplete_output_and_forged_passed_flag_fail_closed(self):
        for response in (ModelResponse("incomplete", text="ok"), candidate(passed=True)):
            state = self.run_model(QueueModel(response))
            self.assertEqual(state.status, RunStatus.FAILED)
            self.assertIsNone(state.final_answer)

    def test_same_call_id_never_reexecutes_a_tool_and_changed_call_is_rejected(self):
        state = state_for()
        control = RunControl(state, RunLimits())
        calls = []
        tool = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"calculate"})))
        def execute(operation, a, b):
            calls.append((a, b))
            return calculate(operation, a, b)
        tool.register(CALCULATOR_SPEC, execute)
        first = ToolCall("stable-id", "calculate", '{"operation":"add","a":1,"b":2}')
        self.assertEqual(control.execute_tool(tool, first, state.context).data, {"result": 3})
        self.assertEqual(control.execute_tool(tool, first, state.context).data, {"result": 3})
        from full_agent.planning_system.errors import InvalidModelOutput
        with self.assertRaises(InvalidModelOutput):
            control.execute_tool(tool, replace(first, arguments='{"operation":"add","a":2,"b":2}'), state.context)
        self.assertEqual(calls, [(1, 2)])
        self.assertEqual(state.tool_call_count, 1)

    def test_step_tool_scope_is_enforced_even_when_run_policy_allows_more(self):
        executed = []
        tools = ToolExecutor(policy=ToolPolicy(allowed_tools=frozenset({"calculate", "extra"})))
        tools.register(CALCULATOR_SPEC, calculate)
        tools.register(ToolSpec("extra", "extra tool", {"type": "object", "properties": {},
            "required": [], "additionalProperties": False}), lambda: executed.append("should not run"))
        model = QueueModel(ModelResponse("completed", [{"type": "function_call", "call_id": "c1",
                           "name": "extra", "arguments": "{}"}]), candidate())
        def check(ctx):
            return CheckResult("step_ok", VerificationStatus.FAILED, "a successful authorized tool result is required")
        state = self.run_model(model, tools=tools, verifier=registry_for(step_check=check), limits=RunLimits(max_fixes=0))
        self.assertEqual(state.status, RunStatus.EXHAUSTED)
        self.assertEqual(executed, [])
        self.assertEqual(state.attempts[0].result.tool_results[0].result.error_code, "STEP_TOOL_NOT_ALLOWED")
        self.assertEqual([t["name"] for t in model.requests[0]["tools"]], ["calculate"])

    def test_persistence_failure_after_tool_execution_does_not_replay_side_effects(self):
        calls = []
        tools = self.calculator()
        original = tools.execute
        def execute(call, context):
            calls.append(call.call_id)
            return original(call, context)
        tools.execute = execute
        model = QueueModel(ModelResponse("completed", [{"type": "function_call", "call_id": "c1",
            "name": "calculate", "arguments": '{"operation":"add","a":1,"b":2}'}]), candidate())
        data = plan_data()
        data["steps"][0]["required_tools"] = ["calculate"]
        class BrokenCheckpoint:
            def save(self, state):
                if state.executed_calls:
                    raise OSError("storage unavailable")
        agent = Agent(AgentServices(PlanningManager(FixedGenerator(data)), ModelStepExecutor(model, tools),
                                   registry_for(), checkpoints=BrokenCheckpoint()))
        state = state_for()
        agent.run(state)
        agent.run(state)
        self.assertEqual(state.status, RunStatus.FAILED)
        self.assertEqual(calls, ["c1"])
        self.assertIn("c1", state.executed_calls)
    def test_sqlite_roundtrip_executed_calls_and_fix_feedback(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.db"
            store = SQLiteCheckpointStore(path)
            self.addCleanup(store.close)
            state = state_for()
            state.status, state.stop_reason = RunStatus.FAILED, "test"
            state.executed_calls["call"] = ExecutedTool(
                "calculate", "{}", ToolResult("call", True, {"result": 3})
            )
            state.failure_counts["failure"] = 2
            store.save(state)
            loaded = store.load(state.context.run_id)
            self.assertEqual(loaded.executed_calls["call"].result.data, {"result": 3})
            self.assertEqual(loaded.failure_counts, {"failure": 2})

    def test_unsupported_schema_and_oversized_state_are_rejected(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.db"
            store = SQLiteCheckpointStore(path, max_state_bytes=1024)
            self.addCleanup(store.close)
            state = state_for()
            state.history = [{"value": "x" * 2000}]
            with self.assertRaisesRegex(ValueError, "runtime_state_too_large"):
                store.save(state)
            store.connection.execute(
                "INSERT INTO runtime_checkpoints VALUES(?,?,?,?,?,?)",
                ("bad", "u", "s", "created", '{"schema_version":99}', "now"),
            )
            with self.assertRaisesRegex(ValueError, "不支持的 Runtime 状态版本"):
                store.load("bad")

    def test_lease_is_exclusive_and_checked_save_rejects_old_owner(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.db"
            store = SQLiteCheckpointStore(path)
            self.addCleanup(store.close)
            owner = store.acquire_lease("run", ttl_seconds=30)
            self.assertIsNotNone(owner)
            other = SQLiteCheckpointStore(path)
            self.assertIsNone(other.acquire_lease("run", ttl_seconds=30))
            other.close()
            state = state_for()
            state.context = ExecutionContext("user", "session", "run")
            with self.assertRaisesRegex(RuntimeError, "runtime_lease_lost"):
                store.save_checked(state, "not-owner")
            store.release_lease("run", owner)

    def test_resume_preserves_completed_steps_and_uses_saved_failure_feedback(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.db"
            store = SQLiteCheckpointStore(path)
            state = state_for()
            state.context = ExecutionContext("user", str(uuid4()), str(uuid4()))
            control = RunControl(state, RunLimits())
            plan = PlanningManager(FixedGenerator(plan_data(True))).create_plan(
                state.task, [], registry_for().list_definitions(), control=control
            )
            plan.steps[0].status = StepStatus.COMPLETED
            plan.steps[0].results = [SourceRef("a-result", "step_output")]
            result = StepResult("ok", artifact_id="a-result")
            state.plan, state.plan_history = plan, [deepcopy(plan)]
            state.results["a"] = result
            state.status = RunStatus.RUNNING
            state.fixes.add("b")
            state.feedbacks["b"] = VerificationReport("step", plan.revision, [], "b", {"b": "old"})
            store.save(state)
            executor = FunctionExecutor()
            agent = Agent(AgentServices(
                PlanningManager(FixedGenerator(plan_data(True))), executor,
                registry_for(), checkpoints=store,
            ))
            resumed = agent.resume(state.context.run_id)
            self.assertEqual(resumed.status, RunStatus.COMPLETED)
            self.assertEqual([call[0] for call in executor.calls], ["b"])
            self.assertEqual([call[1] for call in executor.calls], ["fix"])
            store.close()

    def test_unknown_non_idempotent_side_effect_fails_closed_and_idempotent_retries(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.db"
            for idempotent, expected in ((False, RunStatus.FAILED), (True, RunStatus.COMPLETED)):
                store = SQLiteCheckpointStore(path)
                state = state_for()
                state.context = ExecutionContext("user", str(uuid4()), str(uuid4()))
                control = RunControl(state, RunLimits())
                plan = PlanningManager(FixedGenerator(plan_data())).create_plan(
                    state.task, [], registry_for().list_definitions(), control=control
                )
                plan.steps[0].status = StepStatus.RUNNING
                state.plan, state.plan_history, state.status = plan, [deepcopy(plan)], RunStatus.RUNNING
                state.in_flight_tool = {
                    "call_id": "c1", "name": "write", "arguments": "{}",
                    "permission": "write", "idempotent": idempotent,
                }
                store.save(state)
                agent = Agent(AgentServices(
                    PlanningManager(FixedGenerator(plan_data())), FunctionExecutor(),
                    registry_for(), checkpoints=store,
                ))
                resumed = agent.resume(state.context.run_id)
                self.assertEqual(resumed.status, expected)
                if not idempotent:
                    self.assertEqual(resumed.stop_reason, "side_effect_uncertain")
                store.close()

    def test_background_task_cancel_stops_at_next_cooperative_boundary(self):
        with TemporaryDirectory() as directory:
            path = Path(directory) / "runtime.db"
            store = SQLiteCheckpointStore(path)
            release = Event()
            def work(*args, **kwargs):
                release.wait(timeout=2)
                return StepResult("ok")
            def factory():
                return Agent(AgentServices(
                    PlanningManager(FixedGenerator(plan_data())),
                    FunctionExecutor(work), registry_for(), checkpoints=store,
                    lease_ttl_seconds=5,
                ))
            service = BackgroundTaskService(factory, store)
            state = state_for()
            try:
                service.submit(state)
                time.sleep(0.03)
                service.cancel(state.context.run_id, "user stopped the task")
                release.set()
                result = service.wait(state.context.run_id)
                self.assertEqual(result.status, RunStatus.CANCELLED)
                self.assertEqual(result.stop_reason, "user stopped the task")
                self.assertEqual(service.status(state.context.run_id).status, RunStatus.CANCELLED)
            finally:
                release.set()
                service.shutdown()
                store.close()

    def test_full_offline_harness_with_real_tools_and_sqlite_memory(self):
        with TemporaryDirectory() as directory:
            with create_memory_service(MemoryConfig(database_path=Path(directory)/"memory.db", semantic_enabled=False)) as memory:
                model, tools = DemonstrationModel(), self.calculator()
                services = AgentServices(create_planning_service(model), ModelStepExecutor(model, tools),
                                         create_example_verifier(), memory=memory)
                class BrokenEvents:
                    def emit(self, event):
                        raise RuntimeError("logging down")
                services.events = BrokenEvents()
                state = state_for(TaskSpec("先计算12加8，再把结果乘以3", ("task_complete",)))
                with self.assertLogs("full_agent.runtime.agent", level="WARNING"):
                    Agent(services).run(state)
                self.assertEqual(state.status, RunStatus.COMPLETED)
                self.assertEqual((state.model_call_count, state.tool_call_count, state.fix_count, state.replan_count), (9, 3, 1, 1))
                self.assertEqual(state.final_answer, "60")
                self.assertEqual([s.step_id for s in state.plan.steps if s.status == StepStatus.COMPLETED], ["sum", "total"])
                working = memory.read_working(state.context.user_id, state.context.run_id)
                self.assertEqual(working.facts["runtime.progress"]["phase"], "completed")
                items = [m.payload for m in memory.get_conversation(state.context.user_id, state.context.session_id)]
                call_ids = [i["call_id"] for i in items if i.get("type") == "function_call"]
                output_ids = [i["call_id"] for i in items if i.get("type") == "function_call_output"]
                self.assertEqual(call_ids, output_ids)
                self.assertEqual(memory.recall(state.context.user_id, "计算"), [])

    def test_responses_adapter_uses_injected_sdk_and_preserves_output(self):
        class Item:
            def __init__(self, data):
                self.data = data
            def model_dump(self, **kwargs):
                return self.data
        captured = []
        def create(**kwargs):
            captured.append(kwargs)
            return SimpleNamespace(status="completed", output=[Item({"type": "reasoning", "id": "r"})],
                                   output_text="answer", usage=Item({"total_tokens": 7}))
        client = ResponsesModelClient(ModelConfig("example-model", "https://example.invalid", "test-only-key"),
                                      sdk_client=SimpleNamespace(responses=SimpleNamespace(create=create)))
        response = client.respond({"input": [{"role": "user", "content": "question"}]})
        self.assertEqual(captured[0]["model"], "example-model")
        self.assertNotIn("key", captured[0])
        self.assertEqual(response.output, [{"type": "reasoning", "id": "r"}])
        self.assertEqual(response.usage["total_tokens"], 7)

    @unittest.skipUnless(importlib.util.find_spec("openai"), "可选 OpenAI SDK 未安装")
    def test_real_sdk_serialization_with_local_http_transport(self):
        import httpx
        from openai import OpenAI
        requests = []
        def handle(request):
            requests.append(json.loads(request.content))
            return httpx.Response(200, json={
                "id": "resp_test", "object": "response", "created_at": 1, "model": "example-model",
                "status": "completed", "parallel_tool_calls": True, "tool_choice": "auto", "tools": [],
                "output": [{"type": "message", "id": "msg_test", "status": "completed", "role": "assistant",
                            "content": [{"type": "output_text", "text": "answer", "annotations": []}]}],
                "usage": {"input_tokens": 3, "output_tokens": 2, "total_tokens": 5,
                          "input_tokens_details": {"cached_tokens": 0},
                          "output_tokens_details": {"reasoning_tokens": 0}},
            })
        sdk = OpenAI(api_key="test-only-key", base_url="https://example.invalid/v1", max_retries=0,
                     http_client=httpx.Client(transport=httpx.MockTransport(handle)))
        self.addCleanup(sdk.close)
        client = ResponsesModelClient(ModelConfig("example-model", "https://example.invalid/v1", "test-only-key"), sdk_client=sdk)
        result = client.respond({"instructions": "answer", "input": [{"role": "user", "content": "question"}]})
        self.assertEqual(result.text, "answer")
        self.assertEqual(result.output[0]["content"][0]["text"], "answer")
        self.assertEqual(result.usage["total_tokens"], 5)
        self.assertEqual(requests[0]["max_output_tokens"], 4096)


if __name__ == "__main__":
    unittest.main()
